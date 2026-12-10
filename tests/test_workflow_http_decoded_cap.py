"""The HTTP Request step's size limit counts what a compressed answer expands to.

The step asks for ``Accept-Encoding: identity``, but a server may compress
all the same. The limit is checked while the body is decompressed, so a
small compressed answer is refused before it expands in memory.
"""

from __future__ import annotations

import http.server
import threading
import tracemalloc
import zlib
from collections.abc import Iterator
from typing import Any

import pytest

from fim_one.core.security import ssrf
from fim_one.core.workflow import http_node

MB = 1024 * 1024


def _gzip_of_zeros(size: int) -> bytes:
    z = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    block = b"\0" * MB
    out = [z.compress(block) for _ in range(size // MB)]
    out.append(z.flush())
    return b"".join(out)


_BOMB = _gzip_of_zeros(256 * MB)  # about 250 KB on the wire
_SMALL = b'{"ok": true}'


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        body = _BOMB if self.path == "/bomb" else zlib.compress(_SMALL)
        encoding = "gzip" if self.path == "/bomb" else "deflate"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


@pytest.fixture(scope="module")
def server() -> Iterator[str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _loopback_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssrf, "is_private_ip", lambda ip: False)


async def _read(url: str, max_bytes: int) -> bytes:
    async with http_node._client(30) as client:
        request = client.build_request("GET", url, headers={"Accept-Encoding": "identity"})
        response = await client.send(request, stream=True)
        try:
            return await http_node._read_capped(response, max_bytes)
        finally:
            await response.aclose()


async def test_unasked_compression_is_refused_before_it_expands(server: str) -> None:
    tracemalloc.start()
    try:
        with pytest.raises(http_node._Refused) as caught:
            await _read(f"{server}/bomb", MB)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert caught.value.kind == "response_too_large"
    # One 64 KB network chunk of the bomb decodes to about 67 MB at once.
    assert peak / MB < 16, peak / MB


async def test_a_compressed_answer_within_the_limit_is_decoded(server: str) -> None:
    assert await _read(f"{server}/small", MB) == _SMALL
