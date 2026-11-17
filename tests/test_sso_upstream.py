"""What a provider's answer may cost: its size, its time, and how often it is asked."""

from __future__ import annotations

import gzip
import threading
import time
import tracemalloc
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from fim_one.web import sso


class _Upstream:
    """A provider that answers badly, on a loopback port."""

    def __init__(self) -> None:
        upstream = self
        self.hits: list[str] = []
        self.megabytes_sent = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _start(self, **headers: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                upstream.hits.append(self.path)
                try:
                    if self.path.startswith("/big"):
                        self._start()
                        chunk = b" " * (1024 * 1024)
                        for _ in range(300):
                            self.wfile.write(chunk)
                            upstream.megabytes_sent += 1
                    elif self.path.startswith("/declared"):
                        self._start(Content_Length=str(600 * 1024))
                    elif self.path.startswith("/drip"):
                        self._start()
                        for _ in range(100):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.1)
                    elif self.path.startswith("/gzip"):
                        body = gzip.compress(b" " * (50 * 1024 * 1024))
                        self._start(Content_Encoding="gzip", Content_Length=str(len(body)))
                        self.wfile.write(body)
                    elif self.path.startswith("/small"):
                        body = b'{"ok": true}'
                        self._start(Content_Length=str(len(body)))
                        self.wfile.write(body)
                    else:
                        self.send_response(500)
                        self.end_headers()
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Upstream]:
    server = _Upstream()
    monkeypatch.setenv("SSO_INTERNAL_HOSTS", f"127.0.0.1:{server.port}")
    sso.clear_discovery_cache()
    yield server
    sso.clear_discovery_cache()
    server.close()


class TestSize:
    async def test_a_small_answer_is_read(self, upstream: _Upstream) -> None:
        response = await sso._request("GET", f"{upstream.base}/small", internal_ok=True)

        assert response.status_code == 200 and response.json() == {"ok": True}

    async def test_an_endless_answer_is_dropped_at_the_limit(self, upstream: _Upstream) -> None:
        tracemalloc.start()
        try:
            with pytest.raises(sso.SSOError, match="response too large"):
                await sso._request("GET", f"{upstream.base}/big", internal_ok=True)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

        # Not the 300 MB the server wanted to send: a few reads past the limit.
        assert peak < 16 * 1024 * 1024
        time.sleep(0.2)
        assert upstream.megabytes_sent < 100

    async def test_an_answer_that_declares_itself_too_large_is_not_read(
        self, upstream: _Upstream
    ) -> None:
        with pytest.raises(sso.SSOError, match="response too large"):
            await sso._request("GET", f"{upstream.base}/declared", internal_ok=True)

    async def test_a_compressed_answer_is_refused_unopened(self, upstream: _Upstream) -> None:
        with pytest.raises(sso.SSOError, match="compressed response"):
            await sso._request("GET", f"{upstream.base}/gzip", internal_ok=True)


class TestTime:
    async def test_a_trickling_answer_is_cut_off_at_the_deadline(
        self, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each byte arrives well inside the read timeout; the whole does not."""
        monkeypatch.setattr(sso, "_REQUEST_DEADLINE_SECONDS", 0.5)
        started = time.monotonic()

        with pytest.raises(sso.SSOError) as refused:
            await sso._request("GET", f"{upstream.base}/drip", internal_ok=True)

        assert refused.value.code == "sso_timeout"
        assert time.monotonic() - started < 3

    def test_the_deadline_is_ten_seconds(self) -> None:
        assert sso._REQUEST_DEADLINE_SECONDS == 10.0
        assert sso._MAX_RESPONSE_BYTES == 512 * 1024


class TestAFailureIsNotAskedForAgainAtOnce:
    """Sign-in and logout are open to anyone; a provider that is down is asked
    once a minute, not once per request."""

    async def test_discovery(self, upstream: _Upstream) -> None:
        issuer = f"{upstream.base}/down"
        for _ in range(5):
            with pytest.raises(sso.SSOError):
                await sso.oidc_discover(issuer, internal_ok=True)

        assert len(upstream.hits) == 1

    async def test_the_connection_test_asks_anyway(self, upstream: _Upstream) -> None:
        issuer = f"{upstream.base}/down"
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer, internal_ok=True)
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer, fresh=True, internal_ok=True)

        assert len(upstream.hits) == 2

    async def test_it_is_asked_again_after_a_minute(
        self, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert sso._FAILURE_TTL_SECONDS == 60
        issuer = f"{upstream.base}/down"
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer, internal_ok=True)
        later = time.monotonic() + 61
        monkeypatch.setattr(sso.time, "monotonic", lambda: later)
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer, internal_ok=True)

        assert len(upstream.hits) == 2

    async def test_key_sets(self, upstream: _Upstream) -> None:
        jwks_uri = f"{upstream.base}/down/certs"
        for fresh in (False, True, False, True):
            with pytest.raises(sso.SSOError):
                await sso._jwks(jwks_uri, fresh=fresh, internal_ok=True)

        assert len(upstream.hits) == 1

    async def test_a_document_that_is_wrong_is_remembered_like_one_that_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[str] = []

        async def answer(method: str, url: str, **_: Any) -> httpx.Response:
            asked.append(url)
            return httpx.Response(200, json={"issuer": "https://someone-else.example.test"})

        monkeypatch.setattr(sso, "_request", answer)
        sso.clear_discovery_cache()
        for _ in range(3):
            with pytest.raises(sso.SSOError, match="document is for issuer"):
                await sso.oidc_discover("https://idp.example.test")
        sso.clear_discovery_cache()

        assert len(asked) == 1


class TestTheOperatorsListIsForInstanceWideProviders:
    """``SSO_INTERNAL_HOSTS`` is consulted only when the caller says the
    provider may be internal, which it says for a provider of no organization."""

    async def test_a_listed_host_is_refused_without_it(self, upstream: _Upstream) -> None:
        with pytest.raises(sso.SSOError) as refused:
            await sso._request("GET", f"{upstream.base}/small")

        assert refused.value.code == "sso_provider_error"
        assert upstream.hits == []

    def test_address_checks(self, upstream: _Upstream) -> None:
        sso.check_provider_url(f"{upstream.base}/realm", internal_ok=True)
        with pytest.raises(ValueError):
            sso.check_provider_url(f"{upstream.base}/realm")
        with pytest.raises(ValueError):
            sso.check_provider_url(f"{upstream.base}/realm", internal_ok=False)

    async def test_what_was_read_for_one_is_not_served_to_the_other(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        issuer = "https://idp.example.test/realms/acme"
        asked: list[bool] = []

        async def answer(method: str, url: str, **kwargs: Any) -> httpx.Response:
            asked.append(kwargs["internal_ok"])
            if not kwargs["internal_ok"]:
                raise sso.SSOError("sso_provider_error", "refused")
            return httpx.Response(
                200,
                json={
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/auth",
                    "token_endpoint": f"{issuer}/token",
                    "jwks_uri": f"{issuer}/certs",
                },
            )

        monkeypatch.setattr(sso, "_request", answer)
        monkeypatch.setattr(sso, "check_provider_url", lambda url, **_: None)
        sso.clear_discovery_cache()
        await sso.oidc_discover(issuer, internal_ok=True)
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer)
        sso.clear_discovery_cache()

        assert asked == [True, False]


class _SlowNames:
    """Host names whose lookup takes *seconds*; the rest resolve as before."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, host: str, seconds: float) -> None:
        import socket

        self.lookups = 0
        real = socket.getaddrinfo

        def getaddrinfo(name: Any, *args: Any, **kwargs: Any) -> Any:
            if name == host:
                self.lookups += 1
                time.sleep(seconds)
            return real(name, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def _longest_stall_while(awaitable: Any) -> tuple[float, BaseException | None]:
    """Run *awaitable*; return how long the event loop stood still at most."""
    import asyncio

    stalls: list[float] = []
    stop = asyncio.Event()

    async def tick() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            stalls.append(now - last - 0.02)
            last = now

    ticker = asyncio.create_task(tick())
    failure: BaseException | None = None
    try:
        await awaitable
    except BaseException as exc:  # noqa: BLE001 - the caller looks at it
        failure = exc
    await asyncio.sleep(0.1)
    stop.set()
    await ticker
    return max(stalls), failure


class TestNamesAreLookedUpOffTheEventLoop:
    """A discovery document can name endpoints on a host whose name servers
    answer slowly. Checking them must not stop every other request, and the
    whole read stays within its deadline."""

    issuer = "https://idp.example.test/realms/acme"

    def _discovery(self, monkeypatch: pytest.MonkeyPatch, endpoint_host: str) -> None:
        async def answer(method: str, url: str, **kwargs: Any) -> httpx.Response:
            base = f"https://{endpoint_host}"
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{base}/auth",
                    "token_endpoint": f"{base}/token",
                    "jwks_uri": f"{base}/certs",
                    "userinfo_endpoint": f"{base}/userinfo",
                    "end_session_endpoint": f"{base}/logout",
                },
            )

        monkeypatch.setattr(sso, "_request", answer)
        sso.clear_discovery_cache()

    async def test_a_slow_name_does_not_stall_the_loop_and_fails_in_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        names = _SlowNames(monkeypatch, "slow.example.test", 1.5)
        self._discovery(monkeypatch, "slow.example.test")
        monkeypatch.setattr(sso, "_REQUEST_DEADLINE_SECONDS", 0.5)

        started = time.perf_counter()
        stall, failure = await _longest_stall_while(sso.oidc_discover(self.issuer, fresh=True))
        took = time.perf_counter() - started

        assert isinstance(failure, sso.SSOError) and failure.code == "sso_timeout"
        assert stall < 0.3
        assert took < 1.2
        assert names.lookups == 5  # side by side, not one after another
        sso.clear_discovery_cache()

    async def test_names_that_answer_in_time_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _SlowNames(monkeypatch, "slowish.example.test", 0.2)
        self._discovery(monkeypatch, "slowish.example.test")

        started = time.perf_counter()
        meta = await sso.oidc_discover(self.issuer, fresh=True)

        assert meta["token_endpoint"] == "https://slowish.example.test/token"
        assert time.perf_counter() - started < 0.9
        sso.clear_discovery_cache()
