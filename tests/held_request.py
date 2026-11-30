"""A request sent straight to the application, whose client stays until told to leave.

``httpx``'s transport answers a request and is done with it; the tests of
what a handler does while its client waits, and when that client goes
away, hold the request open themselves.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any


class HeldRequest:
    """One request sent to the application, whose client stays until told to leave."""

    def __init__(
        self,
        app: Any,
        method: str,
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> None:
        self.chunks: list[bytes] = []
        self.headers: dict[str, str] = {}
        self.status: int | None = None
        self.leave = asyncio.Event()
        # Raised by the receive channel once the body has been delivered.
        self.fail: BaseException | None = None
        self._body = json.dumps(payload).encode()
        self._scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1234),
            "headers": [
                (b"host", b"test"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(self._body)).encode()),
                *[(k.lower().encode(), v.encode()) for k, v in headers.items()],
            ],
            "state": {},
        }
        self._delivered = False
        self.task = asyncio.create_task(app(self._scope, self._receive, self._send))

    async def _receive(self) -> dict[str, Any]:
        if not self._delivered:
            self._delivered = True
            return {"type": "http.request", "body": self._body, "more_body": False}
        if self.fail is not None:
            raise self.fail
        await self.leave.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            self.chunks.append(message.get("body", b""))

    def saw(self, marker: bytes) -> bool:
        return any(marker in chunk for chunk in self.chunks)

    async def end(self) -> None:
        self.leave.set()
        await asyncio.wait({self.task}, timeout=20)

    def json(self) -> Any:
        return json.loads(b"".join(self.chunks))
