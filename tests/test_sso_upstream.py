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
        response = await sso._request("GET", f"{upstream.base}/small")

        assert response.status_code == 200 and response.json() == {"ok": True}

    async def test_an_endless_answer_is_dropped_at_the_limit(self, upstream: _Upstream) -> None:
        tracemalloc.start()
        try:
            with pytest.raises(sso.SSOError, match="response too large"):
                await sso._request("GET", f"{upstream.base}/big")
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
            await sso._request("GET", f"{upstream.base}/declared")

    async def test_a_compressed_answer_is_refused_unopened(self, upstream: _Upstream) -> None:
        with pytest.raises(sso.SSOError, match="compressed response"):
            await sso._request("GET", f"{upstream.base}/gzip")


class TestTime:
    async def test_a_trickling_answer_is_cut_off_at_the_deadline(
        self, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each byte arrives well inside the read timeout; the whole does not."""
        monkeypatch.setattr(sso, "_REQUEST_DEADLINE_SECONDS", 0.5)
        started = time.monotonic()

        with pytest.raises(sso.SSOError) as refused:
            await sso._request("GET", f"{upstream.base}/drip")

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
                await sso.oidc_discover(issuer)

        assert len(upstream.hits) == 1

    async def test_the_connection_test_asks_anyway(self, upstream: _Upstream) -> None:
        issuer = f"{upstream.base}/down"
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer)
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer, fresh=True)

        assert len(upstream.hits) == 2

    async def test_it_is_asked_again_after_a_minute(
        self, upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert sso._FAILURE_TTL_SECONDS == 60
        issuer = f"{upstream.base}/down"
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer)
        later = time.monotonic() + 61
        monkeypatch.setattr(sso.time, "monotonic", lambda: later)
        with pytest.raises(sso.SSOError):
            await sso.oidc_discover(issuer)

        assert len(upstream.hits) == 2

    async def test_key_sets(self, upstream: _Upstream) -> None:
        jwks_uri = f"{upstream.base}/down/certs"
        for fresh in (False, True, False, True):
            with pytest.raises(sso.SSOError):
                await sso._jwks(jwks_uri, fresh=fresh)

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
