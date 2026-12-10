"""Reading an outbound HTTP answer under a size limit and a time limit.

Every request to an address a user or a model supplied goes through
:func:`fetch_capped` (or, for a caller that sends the request itself,
:func:`read_capped`). Two limits apply:

* **Size.** What is held in memory is the body *after* decompression, and it
  is counted while it is decompressed, at most :data:`_STEP` bytes at a time.
  A small compressed answer therefore cannot expand past the limit before the
  limit is checked: the body is never decompressed by httpx, which would
  decompress a whole network chunk (one 64 KB chunk of zeros can become
  tens of megabytes) before the caller sees it.
* **Time.** One deadline covers the whole exchange: connecting, every
  redirect hop and reading the body. httpx's own timeout applies to each
  network operation separately, so a server that sends a byte now and then
  would otherwise never time out.

Redirects are followed here, one hop at a time, without reading the body
of a redirect answer (httpx reads it whole). Each hop is sent through the
caller's client, so the SSRF transport checks every address again. The next
address is worked out from the address that was asked for, not from the
request the transport rewrote to the pinned IP address.
"""

from __future__ import annotations

import asyncio
import json
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

# What is asked for: the encodings :class:`_ZlibStage` can decompress in
# bounded steps.
ACCEPTED_ENCODINGS = "gzip, deflate"

# The most decompressed bytes produced by one step.
_STEP = 64 * 1024


class ResponseTooLarge(httpx.HTTPError):
    """The answer is longer than the caller's limit (counted after decompression)."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"The response is larger than the limit of {max_bytes} bytes")
        self.max_bytes = max_bytes


class DeadlineExceeded(httpx.TimeoutException):
    """The exchange, redirects and body included, took longer than its deadline."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"The request did not finish within {seconds:g} seconds")
        self.seconds = seconds


class _ZlibStage:
    """One ``gzip`` or ``deflate`` layer, decompressed at most :data:`_STEP` bytes per step."""

    def __init__(self, encoding: str) -> None:
        # ``deflate`` is meant to carry a zlib header, but some servers send
        # a raw stream; as httpx does, the raw form is tried when the first
        # attempt fails.
        self._raw_fallback = encoding == "deflate"
        wbits = zlib.MAX_WBITS | 16 if encoding in ("gzip", "x-gzip") else zlib.MAX_WBITS
        self._z = zlib.decompressobj(wbits)
        self._first = True

    def feed(self, data: bytes) -> Iterator[bytes]:
        while data:
            try:
                out = self._z.decompress(data, _STEP)
            except zlib.error as exc:
                if self._raw_fallback and self._first:
                    self._first = False
                    self._z = zlib.decompressobj(-zlib.MAX_WBITS)
                    continue
                raise httpx.DecodingError(f"Could not decompress the response: {exc}") from exc
            self._first = False
            data = self._z.unconsumed_tail
            if out:
                yield out
            elif self._z.eof:
                return

    def flush(self) -> Iterator[bytes]:
        try:
            out = self._z.flush()
        except zlib.error as exc:
            raise httpx.DecodingError(f"Could not decompress the response: {exc}") from exc
        # What is left once every input byte was taken in: at most a window.
        for start in range(0, len(out), _STEP):
            yield out[start : start + _STEP]


def _stages(content_encoding: str) -> list[_ZlibStage]:
    """The layers to undo, outermost first.

    As httpx does, ``identity`` and encodings it does not know are passed
    through as they are.
    """
    names = [name.strip().lower() for name in content_encoding.split(",")]
    known = [name for name in names if name in ("gzip", "x-gzip", "deflate")]
    # The header lists them in the order they were applied.
    return [_ZlibStage(name) for name in reversed(known)]


def _through(stages: list[_ZlibStage], data: bytes, start: int = 0) -> Iterator[bytes]:
    if start == len(stages):
        if data:
            yield data
        return
    for piece in stages[start].feed(data):
        yield from _through(stages, piece, start + 1)


def _flushed(stages: list[_ZlibStage]) -> Iterator[bytes]:
    for index, stage in enumerate(stages):
        for piece in stage.flush():
            yield from _through(stages, piece, index + 1)


async def read_capped(
    response: httpx.Response, max_bytes: int, *, truncate: bool = False
) -> tuple[bytes, bool]:
    """The body of a streamed *response*, decompressed, and whether it was cut.

    Longer than *max_bytes*: with *truncate* the first *max_bytes* are kept
    and the rest is not read; otherwise :class:`ResponseTooLarge` is raised.
    The response must have been sent with ``stream=True`` and not read yet.
    """
    bodiless = response.request.method == "HEAD" or response.status_code in (204, 304) or (
        100 <= response.status_code < 200
    )
    if not truncate and not bodiless:
        # A HEAD, 204 or 304 answer declares the length of a body it does not send.
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge(max_bytes)
    if response.is_stream_consumed:
        # Read whole already: only an in-memory transport (``httpx.MockTransport``)
        # hands one over like this.
        whole = response.content
        if len(whole) <= max_bytes:
            return whole, False
        if not truncate:
            raise ResponseTooLarge(max_bytes)
        return whole[:max_bytes], True
    stages = _stages(response.headers.get("content-encoding", ""))
    body = bytearray()

    def full(piece: bytes) -> bool:
        room = max_bytes - len(body)
        if len(piece) <= room:
            body.extend(piece)
            return False
        if not truncate:
            raise ResponseTooLarge(max_bytes)
        body.extend(piece[:room])
        return True

    async for raw in response.aiter_raw():
        for piece in _through(stages, raw):
            if full(piece):
                return bytes(body), True
    for piece in _flushed(stages):
        if full(piece):
            return bytes(body), True
    return bytes(body), False


@dataclass(frozen=True)
class CappedResponse:
    """An answer read by :func:`fetch_capped`.

    ``response`` carries the status and headers; its body was read here and
    is in ``content`` (decompressed). ``url`` is the address that answered,
    as it was asked for (not the IP address the transport connected to).
    """

    response: httpx.Response
    content: bytes
    truncated: bool
    url: httpx.URL

    @property
    def status_code(self) -> int:
        return self.response.status_code

    @property
    def reason_phrase(self) -> str:
        return self.response.reason_phrase

    @property
    def headers(self) -> httpx.Headers:
        return self.response.headers

    @property
    def charset_encoding(self) -> str | None:
        return self.response.charset_encoding

    @property
    def text(self) -> str:
        """The body as text: the declared charset, UTF-8 otherwise (as httpx)."""
        try:
            return self.content.decode(self.charset_encoding or "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.content)

    def raise_for_status(self) -> None:
        self.response.raise_for_status()


def _asks_encoding(headers: Any) -> bool:
    if headers is None:
        return False
    return "accept-encoding" in httpx.Headers(headers)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host.lower(), port


class _NoAuth(httpx.Auth):
    """Sends no credentials, whatever the client or the URL carries."""


async def fetch_capped(
    client: httpx.AsyncClient,
    method: str,
    url: str | httpx.URL,
    *,
    max_bytes: int,
    deadline: float,
    truncate: bool = False,
    follow_redirects: bool = False,
    max_redirects: int | None = None,
    **request_kwargs: Any,
) -> CappedResponse:
    """Send one request with *client* and read the answer under both limits.

    *request_kwargs* are those of :meth:`httpx.AsyncClient.build_request`
    (``headers``, ``params``, ``content``, ``json``, ``cookies``; ``auth`` is
    not one of them: pass it to the client). Raises :class:`ResponseTooLarge`
    (unless *truncate*), :class:`DeadlineExceeded`, ``httpx.TooManyRedirects``,
    ``httpx.RemoteProtocolError`` for a redirect without a usable address,
    and whatever the client raises.

    Credentials go only to the origin (scheme, host and port) of the first
    request. Once a redirect leads elsewhere, that hop and every later one
    are sent without the client's ``auth``, without credentials in the
    URL, without cookies and with none of the caller's headers but those in
    :data:`_CROSS_ORIGIN_HEADERS`, even if a later redirect leads back.
    """
    hop_limit = client.max_redirects if max_redirects is None else max_redirects
    try:
        async with asyncio.timeout(deadline) as limit:
            request = client.build_request(method, url, **request_kwargs)
            if not _asks_encoding(request_kwargs.get("headers")):
                # Only what can be decompressed in bounded steps.
                request.headers["Accept-Encoding"] = ACCEPTED_ENCODINGS
            target = request.url
            first_origin = _origin(target)
            credentials: Any = httpx.USE_CLIENT_DEFAULT
            hops = 0
            while True:
                sent_headers = httpx.Headers(request.headers)
                response = await client.send(
                    request, stream=True, follow_redirects=False, auth=credentials
                )
                try:
                    following = response.next_request
                    if follow_redirects and following is not None:
                        hops += 1
                        if hops > hop_limit:
                            raise httpx.TooManyRedirects(
                                "Exceeded maximum allowed redirects.", request=request
                            )
                        location = httpx.URL(response.headers["location"])
                        if location.scheme and not location.host:
                            # ``http:/path`` names no host; httpx would fill
                            # in the pinned IP address. Refused.
                            raise httpx.RemoteProtocolError(
                                "The redirect's Location has a scheme but no host",
                                request=request,
                            )
                        if location.is_relative_url:
                            # Joined to the address asked for: *request* now
                            # holds the IP address the transport pinned.
                            following.url = target.join(location)
                        if _origin(following.url) != first_origin:
                            credentials = _NO_AUTH
                        following.headers = _next_headers(
                            sent_headers,
                            request.method,
                            following,
                            same_origin=credentials is not _NO_AUTH,
                        )
                        # The next hop names its own TLS server name.
                        following.extensions = {
                            k: v for k, v in following.extensions.items() if k != "sni_hostname"
                        }
                        target = following.url
                        request = following
                        continue
                    body, truncated = await read_capped(response, max_bytes, truncate=truncate)
                    return CappedResponse(
                        response=response, content=body, truncated=truncated, url=target
                    )
                finally:
                    await response.aclose()
    except TimeoutError as exc:
        if limit.expired():
            raise DeadlineExceeded(deadline) from exc
        raise


_NO_AUTH = _NoAuth()

# What a hop to another origin still carries of the previous request's
# headers. A 307 or 308 keeps its body, as httpx does, so its framing stays.
_CROSS_ORIGIN_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "user-agent",
        "content-type",
        "content-length",
        "transfer-encoding",
    }
)
# Headers that describe the body; dropped when a redirect turns the request into a GET.
_BODY_HEADERS = ("content-length", "transfer-encoding", "content-type")


def _next_headers(
    sent: httpx.Headers, sent_method: str, following: httpx.Request, *, same_origin: bool
) -> httpx.Headers:
    """The headers of the next hop, worked out from those of the hop just sent.

    httpx's own choice compares the next address with the pinned IP address
    the transport rewrote the request to, and keeps the client's ``auth``
    for every hop; both are decided here instead.
    """
    if same_origin:
        headers = httpx.Headers(sent)
        jar = following.headers.get("cookie")
        if jar is not None:
            # The client's cookie jar, with what the redirect answer set.
            headers["Cookie"] = jar
    else:
        headers = httpx.Headers(
            {k: v for k, v in sent.items() if k.lower() in _CROSS_ORIGIN_HEADERS}
        )
    if following.method != sent_method:
        # A redirect that turns the request into a GET; httpx dropped the body.
        for name in _BODY_HEADERS:
            headers.pop(name, None)
    headers["Host"] = following.url.netloc.decode("ascii")
    return headers
