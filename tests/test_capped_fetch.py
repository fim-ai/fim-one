"""Outbound answers are read under a size limit and a deadline.

The limit counts the body after decompression, while it is decompressed,
so a small compressed answer cannot expand in memory before it is checked.
Every fetcher that reads an address a user or a model supplied goes through
``fim_one.core.security.capped_fetch``.
"""

from __future__ import annotations

import gzip
import http.server
import threading
import time
import tracemalloc
import zlib
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from fim_one.core.security import ssrf
from fim_one.core.security.capped_fetch import (
    DeadlineExceeded,
    ResponseTooLarge,
    fetch_capped,
    read_capped,
)

MB = 1024 * 1024


def _gzip_of_zeros(size: int) -> bytes:
    """gzip of *size* zero bytes, built without holding them in memory."""
    z = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    block = b"\0" * MB
    out = [z.compress(block) for _ in range(size // MB)]
    out.append(z.flush())
    return b"".join(out)


_BOMB = _gzip_of_zeros(256 * MB)  # about 250 KB on the wire


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str | None]] = []
    # Path, Authorization and Cookie of every request.
    credentials: list[tuple[str, str | None, str | None]] = []

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        _Handler.seen.append((self.path, self.headers.get("Host")))
        _Handler.credentials.append(
            (self.path, self.headers.get("Authorization"), self.headers.get("Cookie"))
        )
        port = self.server.server_address[1]
        if self.path.startswith("/gz"):
            self._send(200, _BOMB, {"Content-Encoding": "gzip"})
        elif self.path == "/big":
            # 50 MB, no length declared.
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            chunk = b"a" * MB
            try:
                for _ in range(50):
                    self.wfile.write(chunk)
            except OSError:
                pass
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"a")
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass
        elif self.path == "/redirect-relative":
            self._send(302, b"", {"Location": "/ok"})
        elif self.path == "/redirect-with-bomb":
            # The redirect's own body is never read.
            self._send(302, _BOMB, {"Location": "/ok", "Content-Encoding": "gzip"})
        elif self.path == "/redirect-loop":
            self._send(302, b"", {"Location": "/redirect-loop"})
        elif self.path == "/to-other-host":
            self._send(302, b"", {"Location": f"http://b.test:{port}/ok"})
        elif self.path == "/to-same-host":
            self._send(302, b"", {"Location": f"http://a.test:{port}/ok"})
        elif self.path == "/to-no-host":
            self._send(302, b"", {"Location": "http:/ok"})
        elif self.path == "/huge-declared":
            # Declares 1 GB and sends nothing (a HEAD answer).
            self.send_response(200)
            self.send_header("Content-Length", str(1024 * MB))
            self.end_headers()
        elif self.path == "/ok":
            self._send(200, b"ok", {"Content-Type": "text/plain"})
        else:
            self._send(404, b"", {})

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.do_GET()


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def loopback_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test server is on loopback; let the guard treat it as public."""
    monkeypatch.setattr(ssrf, "is_private_ip", lambda ip: False)


async def _peak_mb(run: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
    tracemalloc.start()
    try:
        try:
            outcome: Any = await run()
        except Exception as exc:  # noqa: BLE001 - the outcome is checked by the caller
            outcome = exc
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return outcome, peak / MB


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


def _mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class _Wire(httpx.AsyncByteStream):
    """A body as it comes off the network: not read yet, in 64 KB chunks."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> Any:
        for start in range(0, len(self._data), 64 * 1024):
            yield self._data[start : start + 64 * 1024]


def _answer(status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"") -> httpx.Response:
    headers = dict(headers or {})
    headers.setdefault("Content-Length", str(len(body)))
    return httpx.Response(status, headers=headers, stream=_Wire(body))


class TestReadCapped:
    async def test_compressed_answer_is_counted_while_it_expands(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return _answer(200, {"Content-Encoding": "gzip"}, _BOMB)

        async def run() -> Any:
            async with _mock_client(handler) as client:
                return await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)

        outcome, peak = await _peak_mb(run)
        assert isinstance(outcome, ResponseTooLarge)
        # One network chunk of the bomb is the whole 250 KB; decoded at once
        # it would be 256 MB.
        assert peak < 16, peak

    async def test_truncate_keeps_the_first_bytes(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return _answer(200, {"Content-Encoding": "gzip"}, _BOMB)

        async with _mock_client(handler) as client:
            got = await fetch_capped(
                client, "GET", "http://x.test/", max_bytes=1000, deadline=10, truncate=True
            )
        assert got.truncated is True
        assert got.content == b"\0" * 1000

    async def test_declared_length_over_the_limit_is_refused_before_reading(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return _answer(200, {}, b"x" * 2000)

        async with _mock_client(handler) as client:
            with pytest.raises(ResponseTooLarge):
                await fetch_capped(client, "GET", "http://x.test/", max_bytes=1000, deadline=10)

    @pytest.mark.parametrize(
        ("encoding", "encode"),
        [
            ("", lambda b: b),
            ("identity", lambda b: b),
            ("gzip", gzip.compress),
            ("x-gzip", gzip.compress),
            ("deflate", zlib.compress),
            # A raw deflate stream, as some servers send.
            ("deflate", lambda b: zlib.compress(b)[2:-4]),
            ("gzip, gzip", lambda b: gzip.compress(gzip.compress(b))),
            ("br-unknown", lambda b: b),
        ],
    )
    async def test_decodes_like_httpx(self, encoding: str, encode: Callable[[bytes], bytes]) -> None:
        body = b"hello world " * 20_000

        def handler(request: httpx.Request) -> httpx.Response:
            headers = {"Content-Encoding": encoding} if encoding else {}
            return _answer(200, headers, encode(body))

        async with _mock_client(handler) as client:
            got = await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)
        assert got.content == body
        assert got.truncated is False

    async def test_garbage_under_gzip_is_a_decoding_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return _answer(200, {"Content-Encoding": "gzip"}, b"not gzip")

        async with _mock_client(handler) as client:
            with pytest.raises(httpx.DecodingError):
                await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)

    async def test_asks_only_for_what_it_can_decode(self) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return _answer()

        async with _mock_client(handler) as client:
            await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)
            await fetch_capped(
                client,
                "GET",
                "http://x.test/",
                max_bytes=MB,
                deadline=10,
                headers={"Accept-Encoding": "identity"},
            )
        assert sent[0].headers["accept-encoding"] == "gzip, deflate"
        assert sent[1].headers["accept-encoding"] == "identity"

    async def test_answer_read_in_memory_is_still_capped(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"x" * 2000)

        async with _mock_client(handler) as client:
            got = await fetch_capped(
                client, "GET", "http://x.test/", max_bytes=1000, deadline=10, truncate=True
            )
            assert (got.content, got.truncated) == (b"x" * 1000, True)
            with pytest.raises(ResponseTooLarge):
                await fetch_capped(client, "GET", "http://x.test/", max_bytes=1000, deadline=10)

    async def test_text_and_json(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json; charset=latin-1"},
                content='{"a": "é"}'.encode("latin-1"),
            )

        async with _mock_client(handler) as client:
            got = await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)
        assert got.text == '{"a": "é"}'
        assert got.status_code == 200


# ---------------------------------------------------------------------------
# Deadline and redirects, against a real socket
# ---------------------------------------------------------------------------


class TestExchange:
    async def test_deadline_covers_a_trickling_body(self, server: str, loopback_allowed: None) -> None:
        started = time.monotonic()
        async with ssrf.get_safe_async_client(timeout=5) as client:
            with pytest.raises(DeadlineExceeded):
                await fetch_capped(client, "GET", f"{server}/slow", max_bytes=MB, deadline=1)
        assert time.monotonic() - started < 4

    async def test_redirect_body_is_not_read(self, server: str, loopback_allowed: None) -> None:
        async def run() -> Any:
            async with ssrf.get_safe_async_client(timeout=10) as client:
                return await fetch_capped(
                    client,
                    "GET",
                    f"{server}/redirect-with-bomb",
                    max_bytes=MB,
                    deadline=10,
                    follow_redirects=True,
                )

        got, peak = await _peak_mb(run)
        assert not isinstance(got, Exception), got
        assert got.content == b"ok"
        assert peak < 16, peak

    async def test_too_many_redirects(self, server: str, loopback_allowed: None) -> None:
        async with ssrf.get_safe_async_client(timeout=10) as client:
            with pytest.raises(httpx.TooManyRedirects):
                await fetch_capped(
                    client,
                    "GET",
                    f"{server}/redirect-loop",
                    max_bytes=MB,
                    deadline=10,
                    follow_redirects=True,
                    max_redirects=3,
                )

    async def test_relative_redirect_keeps_the_host_name(self, server: str) -> None:
        """The next hop is worked out from the name asked for, not the pinned IP."""
        port = server.rsplit(":", 1)[1]
        checked: list[str] = []

        async def resolver(host: str) -> str:
            checked.append(host)
            return "127.0.0.1"

        _Handler.seen.clear()
        transport = ssrf.SSRFSafeTransport(resolver=resolver)
        async with ssrf.get_safe_async_client(transport=transport, timeout=10) as client:
            got = await fetch_capped(
                client,
                "GET",
                f"http://public.example:{port}/redirect-relative",
                max_bytes=MB,
                deadline=10,
                follow_redirects=True,
            )
        assert got.content == b"ok"
        assert checked == ["public.example", "public.example"]
        assert _Handler.seen[-1] == ("/ok", f"public.example:{port}")
        assert str(got.url) == f"http://public.example:{port}/ok"

    async def test_every_hop_is_checked(self, server: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """A redirect to an internal address is refused by the transport."""
        port = server.rsplit(":", 1)[1]

        async def resolver(host: str) -> str:
            return "127.0.0.1"

        def handler_redirects_to_loopback(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": f"http://127.0.0.1:{port}/ok"})

        transport = ssrf.SSRFSafeTransport(resolver=resolver)
        monkeypatch.setattr(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            AsyncMock(side_effect=lambda req: handler_redirects_to_loopback(req)),
        )
        async with ssrf.get_safe_async_client(transport=transport, timeout=10) as client:
            with pytest.raises(ValueError, match="SSRF blocked"):
                await fetch_capped(
                    client,
                    "GET",
                    "http://public.example/start",
                    max_bytes=MB,
                    deadline=10,
                    follow_redirects=True,
                )


# ---------------------------------------------------------------------------
# The fetchers that use it
# ---------------------------------------------------------------------------


class TestFetchers:
    async def test_http_request_tool_reads_at_most_200_kb(
        self, server: str, loopback_allowed: None
    ) -> None:
        from fim_one.core.tool.builtin.http_request import HttpRequestTool

        out, peak = await _peak_mb(lambda: HttpRequestTool().run(url=f"{server}/big"))
        assert isinstance(out, str) and out.startswith("HTTP 200")
        assert peak < 16, peak

    async def test_http_request_tool_gzip_answer(self, server: str, loopback_allowed: None) -> None:
        from fim_one.core.tool.builtin.http_request import HttpRequestTool

        out, peak = await _peak_mb(lambda: HttpRequestTool().run(url=f"{server}/gz"))
        assert isinstance(out, str) and out.startswith("HTTP 200")
        assert peak < 16, peak

    async def test_http_request_tool_deadline(self, server: str, loopback_allowed: None) -> None:
        from fim_one.core.tool.builtin.http_request import HttpRequestTool

        out = await HttpRequestTool().run(url=f"{server}/slow", timeout=1)
        assert out == "[Timeout] Request timed out after 1s"

    async def test_web_fetch_reads_at_most_its_limit(
        self, server: str, loopback_allowed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.web.fetch import httpx_fetch

        monkeypatch.setattr(httpx_fetch, "MAX_PAGE_BYTES", MB)
        text, peak = await _peak_mb(lambda: httpx_fetch.HttpxFetch().fetch(f"{server}/big"))
        assert isinstance(text, str) and len(text) == MB
        assert peak < 16, peak

    async def test_kb_file_download_stops_at_the_limit(
        self, server: str, loopback_allowed: None
    ) -> None:
        from fim_one.rag.url_importer import resolve_url

        outcome, peak = await _peak_mb(
            lambda: resolve_url(f"{server}/gz/a.txt", "k", max_bytes=MB)
        )
        assert isinstance(outcome, ResponseTooLarge)
        assert peak < 16, peak

    async def test_kb_url_import_refuses_a_file_over_the_upload_limit(
        self,
        server: str,
        loopback_allowed: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from fim_one.web.api import knowledge_bases as kb_api
        from fim_one.web.schemas.knowledge_base import ImportUrlsRequest

        monkeypatch.setenv("JINA_API_KEY", "dummy")
        monkeypatch.setattr(kb_api, "_MAX_FILE_SIZE", MB)
        monkeypatch.setattr(kb_api, "_UPLOADS_DIR", tmp_path)
        monkeypatch.setattr(kb_api, "_get_owned_kb", AsyncMock(return_value=MagicMock()))
        db = MagicMock()

        response = await kb_api.import_urls(
            "kb1",
            ImportUrlsRequest(urls=[f"{server}/gz/a.txt"]),
            current_user=MagicMock(id="u1"),
            db=db,
        )
        [result] = response.data["results"]
        assert result["status"] == "failed"
        # The same words an upload over the limit gets.
        assert result["error"] == "File exceeds the 1 MB limit"
        assert list((tmp_path / "kb1").iterdir()) == []
        db.add.assert_not_called()

    async def test_openapi_spec_url_stops_at_the_limit(
        self, server: str, loopback_allowed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.web.api import connectors as connectors_api
        from fim_one.web.exceptions import AppError
        from fim_one.web.schemas.connector import OpenAPIImportRequest

        monkeypatch.setattr(connectors_api, "OPENAPI_SPEC_MAX_BYTES", MB)
        body = OpenAPIImportRequest(spec_url=f"{server}/gz")
        outcome, peak = await _peak_mb(lambda: connectors_api._resolve_openapi_spec(body))
        assert isinstance(outcome, AppError)
        assert outcome.error_code == "spec_fetch_failed"
        assert peak < 16, peak

    async def test_connector_action_refuses_an_oversize_answer(
        self, server: str, loopback_allowed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fim_one.core.tool.connector import adapter as adapter_mod
        from fim_one.core.tool.connector.adapter import ConnectorToolAdapter

        monkeypatch.setattr(adapter_mod, "CONNECTOR_RESPONSE_MAX_BYTES", MB)
        tool = ConnectorToolAdapter(
            connector_name="cap-test",
            connector_base_url=server,
            connector_auth_type="none",
            connector_auth_config=None,
            action_name="bomb",
            action_description="bomb",
            action_method="GET",
            action_path="/gz",
            action_parameters_schema=None,
            action_request_body_template=None,
            action_response_extract=None,
            action_requires_confirmation=False,
            on_call_complete=None,
        )
        out, peak = await _peak_mb(tool.run)
        assert out == f"[Error] The response is larger than the limit of {MB} bytes"
        assert peak < 16, peak


# ---------------------------------------------------------------------------
# Credentials across redirects
# ---------------------------------------------------------------------------


def _two_hosts_client(server: str, **kw: Any) -> httpx.AsyncClient:
    """a.test and b.test both resolve to the test server: two origins, one socket."""

    async def resolver(host: str) -> str:
        assert host in ("a.test", "b.test")
        return "127.0.0.1"

    return ssrf.get_safe_async_client(
        transport=ssrf.SSRFSafeTransport(resolver=resolver), timeout=10, **kw
    )


_CREDENTIAL_KINDS = {
    "client_auth": ({"auth": httpx.BasicAuth("user", "pw")}, {}),
    "header": ({}, {"headers": {"Authorization": "Bearer SECRET"}}),
    "cookie": ({}, {"headers": {"Cookie": "sid=SECRET"}}),
    "client_cookie": ({"cookies": {"sid": "SECRET"}}, {}),
}


class TestCredentialsAcrossRedirects:
    @pytest.mark.parametrize("kind", sorted(_CREDENTIAL_KINDS))
    @pytest.mark.parametrize(
        ("path", "same_origin"),
        [("/to-other-host", False), ("/to-same-host", True), ("/redirect-relative", True)],
    )
    async def test_credentials_stay_with_their_origin(
        self, server: str, kind: str, path: str, same_origin: bool
    ) -> None:
        port = server.rsplit(":", 1)[1]
        client_kw, request_kw = _CREDENTIAL_KINDS[kind]
        _Handler.credentials.clear()
        async with _two_hosts_client(server, **client_kw) as client:
            got = await fetch_capped(
                client,
                "GET",
                f"http://a.test:{port}{path}",
                max_bytes=MB,
                deadline=10,
                follow_redirects=True,
                **request_kw,
            )
        assert got.content == b"ok"
        (first_path, *first), (last_path, *last) = _Handler.credentials[-2:]
        assert (first_path, last_path) == (path, "/ok")
        assert any(first), first  # the first request carries the credential
        if same_origin:
            assert last == first
        else:
            assert last == [None, None]

    async def test_credentials_do_not_come_back_after_leaving(self, server: str) -> None:
        """Hop 1 leaves the origin; hop 2 returns to it and still carries nothing."""
        port = server.rsplit(":", 1)[1]
        _Handler.credentials.clear()
        async with _two_hosts_client(server, auth=httpx.BasicAuth("user", "pw")) as client:
            # b.test redirects back to a.test.
            got = await fetch_capped(
                client,
                "GET",
                f"http://b.test:{port}/to-same-host",
                max_bytes=MB,
                deadline=10,
                follow_redirects=True,
            )
        assert got.content == b"ok"
        assert _Handler.credentials[-1][1] is None

    async def test_location_with_scheme_and_no_host_is_refused(self, server: str) -> None:
        port = server.rsplit(":", 1)[1]
        async with _two_hosts_client(server) as client:
            with pytest.raises(httpx.RemoteProtocolError):
                await fetch_capped(
                    client,
                    "GET",
                    f"http://a.test:{port}/to-no-host",
                    max_bytes=MB,
                    deadline=10,
                    follow_redirects=True,
                )


class TestBodilessAnswers:
    async def test_head_is_not_judged_by_its_declared_length(
        self, server: str, loopback_allowed: None
    ) -> None:
        async with ssrf.get_safe_async_client(timeout=10) as client:
            got = await fetch_capped(
                client, "HEAD", f"{server}/huge-declared", max_bytes=MB, deadline=10
            )
        assert (got.status_code, got.content) == (200, b"")

    @pytest.mark.parametrize("status", [204, 304])
    async def test_no_content_answers_are_not_judged_by_a_declared_length(
        self, status: int
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, headers={"Content-Length": str(1024 * MB)}, stream=_Wire(b""))

        async with _mock_client(handler) as client:
            got = await fetch_capped(client, "GET", "http://x.test/", max_bytes=MB, deadline=10)
        assert got.content == b""


class TestKnowledgeBaseImportDeadline:
    def test_scales_with_the_size_limit(self) -> None:
        from fim_one.rag.url_importer import file_deadline_seconds

        assert file_deadline_seconds(MB) == 120.0
        assert file_deadline_seconds(50 * MB) == 200.0
        assert file_deadline_seconds(200 * MB) == 800.0
