"""Shared pytest fixtures for fim-one tests."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import urllib.request
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from fim_one.core.agent import ReActAgent
from fim_one.core.model import ChatMessage, LLMResult
from fim_one.core.tool import BaseTool, ToolRegistry

from .fake_llm import FakeLLM
from .pool_guard import Nested, Watch, watch

# ---------------------------------------------------------------------------
# SQLite test databases use the same journal settings as the application.
#
# ``fim_one.db.engine.init_db`` puts every SQLite connection in WAL mode, but
# most tests build their own engine and so ran in the default rollback-journal
# mode, where every commit creates, writes and deletes a ``-journal`` file.
# On macOS each of those is an FSEvents notification that fseventsd and
# Spotlight must process; on the file-DB tests WAL cut them from about 46,800
# to 3,400 per run.  The PRAGMAs mirror ``init_db`` (``foreign_keys`` aside,
# which tests opt into themselves) so lock behaviour matches the app.
# Postgres connections are left untouched.
# ---------------------------------------------------------------------------


def _sqlite_wal_for_tests(dbapi_conn: Any, _record: Any) -> None:
    if "sqlite" not in type(dbapi_conn).__module__:
        return
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA busy_timeout=30000")
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
        except Exception as exc:
            # A read-only connection can run the schema check, but it cannot
            # change journal mode. Leave that database as it is.
            message = str(exc).lower()
            if "readonly" not in message and "read-only" not in message:
                raise
    finally:
        cur.close()


try:  # SQLAlchemy ships with the optional ``web`` extra.
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
except ImportError:
    pass
else:
    event.listen(Engine, "connect", _sqlite_wal_for_tests)


# ---------------------------------------------------------------------------
# FakeLLM -- the shared scripted LLM, re-exported so tests can keep importing
# it from conftest alongside EchoTool.  Implementation: tests/fake_llm.py.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# EchoTool -- a trivial tool that echoes its input
# ---------------------------------------------------------------------------


class EchoTool(BaseTool):
    """A simple tool that returns its ``text`` argument verbatim."""

    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echoes the input text back."

    @property
    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Text to echo.",
                },
            },
            "required": ["text"],
        }

    async def run(self, **kwargs: Any) -> str:
        return kwargs.get("text", "")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_llm() -> FakeLLM:
    """Return a ``FakeLLM`` with a single default final-answer response."""
    default_response = LLMResult(
        message=ChatMessage(
            role="assistant",
            content=json.dumps(
                {
                    "type": "final_answer",
                    "reasoning": "No further action needed.",
                    "answer": "42",
                }
            ),
        ),
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )
    return FakeLLM(responses=[default_response])


@pytest.fixture()
def tool_registry() -> ToolRegistry:
    """Return a ``ToolRegistry`` pre-loaded with an ``EchoTool``."""
    registry = ToolRegistry()
    registry.register(EchoTool())
    return registry


@pytest.fixture()
def mock_agent(mock_llm: FakeLLM, tool_registry: ToolRegistry) -> ReActAgent:
    """Return a ``ReActAgent`` wired to the fake LLM and echo tool registry."""
    return ReActAgent(llm=mock_llm, tools=tool_registry, max_iterations=5)


@pytest.fixture(autouse=True)
def _human_intervention_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the Human Intervention switch at its default (off).

    The switch is read from the environment, so a developer's exported
    ``WORKFLOW_HUMAN_INTERVENTION_ENABLED`` would otherwise decide what the
    workflow tests see.
    """
    monkeypatch.delenv("WORKFLOW_HUMAN_INTERVENTION_ENABLED", raising=False)
    # The HTTP Request switch likewise (on by default).
    monkeypatch.delenv("WORKFLOW_HTTP_REQUEST_ENABLED", raising=False)


@pytest.fixture(autouse=True)
def _fresh_refusal_throttle() -> Iterator[None]:
    """Start every test with nothing counted by the audit refusal throttle.

    It is per process: without this, the tenth failed sign-in for an unknown
    account anywhere in the run would decide what a later test sees.
    """
    from fim_one.core.audit import refusals

    refusals._throttle.reset()
    refusals._summary_pending.clear()
    yield
    refusals._throttle.reset()
    refusals._summary_pending.clear()


@pytest.fixture()
def human_intervention_enabled(
    _human_intervention_default: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switch Human Intervention workflow nodes on (they are off by default)."""
    monkeypatch.setenv("WORKFLOW_HUMAN_INTERVENTION_ENABLED", "true")


@pytest.fixture(autouse=True)
def _fresh_api_key_usage() -> Iterator[None]:
    """Start and end every test with nothing counted in the usage buffers.

    They are per process and nothing writes them when no app lifespan runs:
    without this, the uses one test counted would be written by the next
    test that flushes.
    """
    from fim_one.web import api_key_usage

    api_key_usage.reset()
    yield
    api_key_usage.reset()


@pytest.fixture(autouse=True, scope="session")
def _uploads_outside_the_checkout(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point ``UPLOADS_DIR`` at the test session's temporary directory.

    ``create_app()`` creates the uploads directory; with the default
    (``uploads`` in the working directory) every test that builds the app
    left one in the checkout. Session-scoped, so module-scoped app fixtures
    see it too. A test that sets ``UPLOADS_DIR`` itself still decides.
    """
    patch = pytest.MonkeyPatch()
    patch.setenv("UPLOADS_DIR", str(tmp_path_factory.getbasetemp() / "uploads"))
    yield
    patch.undo()


class RealNetworkBlocked(OSError):
    """A test tried to connect to a host other than this machine."""


def _host_name(host: object) -> str:
    if isinstance(host, bytes | bytearray):
        return bytes(host).decode("ascii", "replace")
    return str(host)


def _is_local_host(host: object) -> bool:
    """Whether *host* names this machine (or nothing, as when binding)."""
    if host is None:
        return True
    name = _host_name(host).split("%", 1)[0].strip("[]").lower()
    if name in ("", "localhost"):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


@pytest.fixture(autouse=True, scope="session")
def _no_real_network() -> Iterator[None]:
    """Refuse every connection that would leave this machine.

    Tests mock the services they talk to, but a fixture row is real
    configuration: a Feishu channel a test happens to send through would
    post to ``open.feishu.cn``, an email channel would dial its SMTP host.
    With this in place such a send fails (``RealNetworkBlocked``, an
    ``OSError``, so the code under test reports it like any unreachable
    host) and nothing goes out. Loopback and unix sockets stay open for
    local listeners and a local test database. Name lookups are left
    alone, apart from the test names :func:`_public_test_domains` answers:
    the outbound-address checks still resolve every other host.

    The operating system's proxy settings are ignored as well: httpx and
    urllib read them (on macOS and Windows) when no proxy variable is set,
    and a local proxy is a loopback address that would carry the request
    out. ``NO_PROXY=*`` is set for the session so no client picks one up,
    and the proxy variables of the shell that started the tests are removed.
    """
    patch = pytest.MonkeyPatch()
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto

    def _check(address: object) -> None:
        # AF_INET / AF_INET6 addresses are tuples; a unix socket path is not.
        if isinstance(address, tuple) and address and not _is_local_host(address[0]):
            raise RealNetworkBlocked(f"tests may not connect to {_host_name(address[0])!r}")

    def connect(self: socket.socket, address: Any) -> None:
        _check(address)
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        _check(address)
        return real_connect_ex(self, address)

    def sendto(self: socket.socket, *args: Any) -> int:
        _check(args[-1])
        return real_sendto(self, *args)

    # ``NO_PROXY=*`` is what the HTTP clients themselves honour (httpx binds
    # ``getproxies`` at import, so replacing the function alone misses it);
    # with a proxy variable present the system settings are not consulted.
    patch.setenv("NO_PROXY", "*")
    patch.setenv("no_proxy", "*")
    # A developer's own proxy (``HTTPS_PROXY=...`` in the shell) is bypassed
    # by the line above, but is still configuration a client could read.
    for scheme in ("http", "https", "all"):
        patch.delenv(f"{scheme}_proxy", raising=False)
        patch.delenv(f"{scheme.upper()}_PROXY", raising=False)
    patch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    patch.setattr(socket.socket, "connect", connect)
    patch.setattr(socket.socket, "connect_ex", connect_ex)
    patch.setattr(socket.socket, "sendto", sendto)
    yield
    patch.undo()


# TEST-NET-3 and the IPv6 documentation prefix. Neither is in the
# outbound-address block list, and neither is a host anything can reach.
_TEST_DOMAIN_IPV4 = "203.0.113.10"
_TEST_DOMAIN_IPV6 = "2001:db8::10"


def _test_domain_name(host: object) -> str | None:
    """A reserved test name the suite uses as a public host, or None.

    ``*.test`` and ``*.example.test`` are reserved and do not resolve
    (``m.test``, ``api.example.test``). Subdomains of ``example.com``
    (``api.example.com``, ``mcp.example.com``) mostly do not either. The
    apex ``example.com`` does resolve, and is left to the real resolver.
    """
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeError:
            return None
    if not isinstance(host, str) or not host:
        return None
    name = host.split("%", 1)[0].strip("[]").rstrip(".").lower()
    if name == "example.com":
        return None
    if name.endswith(".test") or name.endswith(".example.com"):
        return name
    return None


def _test_domain_port(port: object) -> int:
    if port is None or port == "":
        return 0
    if isinstance(port, int):
        return port
    if isinstance(port, str):
        if port.isdigit():
            return int(port)
        try:
            return socket.getservbyname(port)
        except OSError:
            return 0
    return 0


def _test_domain_answer(
    port: object, family: int, socktype: int, proto: int
) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
    """One public address for a test domain, in ``getaddrinfo``'s shape."""
    number = _test_domain_port(port)
    kind = socktype or socket.SOCK_STREAM
    protocol = proto or (socket.IPPROTO_TCP if kind == socket.SOCK_STREAM else 0)
    if family == socket.AF_INET6:
        return [(socket.AF_INET6, kind, protocol, "", (_TEST_DOMAIN_IPV6, number, 0, 0))]
    return [(socket.AF_INET, kind, protocol, "", (_TEST_DOMAIN_IPV4, number))]


@pytest.fixture(autouse=True, scope="session")
def _public_test_domains() -> Iterator[None]:
    """Resolve test-domain names to a public documentation address.

    The outbound-address check refuses a name that does not resolve, with
    the same answer it gives an internal address. A test that names a
    public host ``m.test``, ``api.example.test`` or ``mcp.example.com`` was
    refused because those names have no DNS record. The check is unchanged:
    this only answers those names, and a test that replaces
    ``socket.getaddrinfo`` still decides what its own lookups return.
    """
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(
        host: object,
        port: object,
        family: int = 0,
        socktype: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
        if _test_domain_name(host) is not None:
            return _test_domain_answer(port, family, socktype, proto)
        return real_getaddrinfo(host, port, family, socktype, proto, flags)

    patch = pytest.MonkeyPatch()
    patch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def _assembly_ports() -> None:
    """Register the assembly layer's ports the way the app does at start-up.

    The real web implementations, so a test that replaces one of their
    ingredients (the usage numbers, the plan check) sees it take effect. A
    test of the unregistered state unregisters the port itself.
    """
    from fim_one.web.services.assembly_ports import register_assembly_ports

    register_assembly_ports()


@pytest.fixture()
def audit_backend() -> str:
    """The database the audit harness's ``world`` runs on (``tests/audit/harness.py``).

    SQLite. A module that should also run on PostgreSQL overrides it with
    ``@pytest.fixture(params=backends())``.
    """
    return "sqlite"


# ---------------------------------------------------------------------------
# One pooled connection per task at a time (tests/pool_guard.py)
# ---------------------------------------------------------------------------

_POOL_GUARD_REPORT = os.environ.get("FIM_POOL_GUARD") == "report"
_nested_by_site: Counter[Nested] = Counter()
_nested_by_test: Counter[str] = Counter()


@pytest.fixture()
def nested_checkouts() -> Iterator[Watch]:
    """Fail the test if the application checked out a second connection while holding one.

    A module whose requests must each get by on one connection asks for it
    in every test::

        pytestmark = pytest.mark.usefixtures("nested_checkouts")
    """
    with watch() as seen:
        yield seen
    assert not seen.unknown(), (
        "a task checked out a pooled connection while it held another "
        "(release the first, or do both reads on one session):\n" + seen.describe()
    )


@pytest.fixture(autouse=True)
def _nested_checkout_report(request: pytest.FixtureRequest) -> Iterator[None]:
    """With ``FIM_POOL_GUARD=report``: watch every test, fail none, list the sites at the end."""
    if not _POOL_GUARD_REPORT or "nested_checkouts" in request.fixturenames:
        yield
        return
    with watch() as seen:
        yield
    if seen.found:
        _nested_by_site.update(seen.found)
        _nested_by_test[request.node.nodeid] += len(seen.found)
        out = os.environ.get("FIM_POOL_GUARD_OUT")
        if out:
            # One line per nested checkout: a run cut short keeps what it saw.
            with open(out, "a", encoding="utf-8") as handle:
                for nested in seen.found:
                    handle.write(
                        json.dumps(
                            {"test": request.node.nodeid, "held": nested.held, "asked": nested.asked}
                        )
                        + "\n"
                    )


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if not _POOL_GUARD_REPORT:
        return
    terminalreporter.section("nested pool checkouts")
    terminalreporter.write_line(
        f"{sum(_nested_by_site.values())} nested checkouts at {len(_nested_by_site)} sites "
        f"in {len(_nested_by_test)} tests"
    )
    for site, count in _nested_by_site.most_common():
        terminalreporter.write_line(f"{count:6d}  {site}")
    terminalreporter.write_line("tests:")
    for nodeid, count in _nested_by_test.most_common():
        terminalreporter.write_line(f"{count:6d}  {nodeid}")


@pytest.fixture(autouse=True)
def _no_model_registry_from_another_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model registry is cached per process: one built from another test's
    environment (no key, another model) would be used here."""
    deps = sys.modules.get("fim_one.web.deps")
    if deps is not None:
        monkeypatch.setattr(deps, "_cached_registry", None)
        monkeypatch.setattr(deps, "_cached_registry_version", -1)
