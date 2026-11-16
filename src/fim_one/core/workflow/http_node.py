"""HTTP Request step: one outbound HTTP call.

Every address the step connects to is checked against the outbound policy
(``core.security.ssrf``): the one it is given and each one a redirect
leads to. Headers that carry a secret are filled in from variables (the
blueprint schema refuses them as plain text). A redirect to another origin
carries none of the author's headers except the few in
:data:`_CROSS_ORIGIN_HEADERS`.

Every request the step sends, each hop of a redirect included, leaves a
call record (``connector_call_logs``, kind ``http``): the run, the step,
the method, where it went (scheme, host and path, with each path segment
a variable fills in written ``***``), the status or the kind of error, how
long it took and who ran it. The records are written after
the exchange, in a task of their own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from fim_one.core.security import get_safe_async_client, resolve_and_check

from .limits import (
    HTTP_DEFAULT_RESPONSE_BYTES,
    HTTP_DEFAULT_TIMEOUT_SECONDS,
    HTTP_MAX_REDIRECTS,
    HTTP_MAX_REQUEST_BODY_BYTES,
    HTTP_MAX_RESPONSE_BYTES,
    HTTP_MAX_TIMEOUT_SECONDS,
    HTTP_RESERVED_HEADERS,
)
from .masking import MASK, basic_credentials, masked
from .node_gates import HTTP_REQUEST_DISABLED_DETAIL, http_request_enabled
from .nodes import (
    _filled_json_text,
    _missing_identity,
    _ms_since,
    _step_call_context,
    _StepFailed,
    _store_output,
)
from .types import ExecutionContext, NodeResult, NodeStatus, WorkflowNodeDef
from .variable_store import VARIABLE_REFERENCE, VariableStore

logger = logging.getLogger(__name__)

_USER_AGENT = "FIM-One/1.0 (workflow HTTP request step)"
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
_NO_VALUE = object()
_ERROR_BODY_PREVIEW = 300
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# What the step itself sends. No compression unless the author asks for it:
# the size limit is then a limit on what is received, not on what it
# expands to.
_OWN_HEADERS = {"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"}
# The author's headers a redirect to another origin still carries, and only
# with a value written as plain text. Any header can hold a secret, whatever
# its name, so every other one stays with the origin its author wrote.
_CROSS_ORIGIN_HEADERS = frozenset({"user-agent", "accept", "accept-language"})


# What a call record names the step as (the resource column).
_RECORD_NAME = "HTTP Request"


class _Refused(_StepFailed):
    """The step's own refusal of a request; ``kind`` is what its call
    record says instead of the text, which can quote the address."""

    def __init__(self, detail: str, kind: str) -> None:
        super().__init__(detail)
        self.kind = kind


def _client(timeout: float) -> httpx.AsyncClient:
    """The client a request is sent with. Redirects are followed by the
    step itself, one checked hop at a time."""
    return get_safe_async_client(timeout=timeout, follow_redirects=False)


async def _check_address(url: httpx.URL) -> None:
    """Refuse *url* unless it is http(s) to a public address."""
    if url.scheme not in ("http", "https"):
        raise _Refused(
            f"Blocked URL scheme '{url.scheme}': only http and https are allowed",
            "blocked_address",
        )
    if not url.host:
        raise _Refused("The URL has no host", "invalid_url")
    try:
        # getaddrinfo blocks; keep it off the event loop.
        await asyncio.to_thread(resolve_and_check, url.host)
    except ValueError as refused:
        raise _Refused(str(refused), "blocked_address") from None


def _as_filled(value: Any) -> str:
    """A variable's value as the text a reference to it is filled in with."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


async def _filled_text(store: VariableStore, written: str, what: str, filled: set[str]) -> str:
    """*written* with its ``{{variable}}`` references filled in.

    The values are added to *filled*.

    A reference nothing has set fails the step: the text ``{{env.API_TOKEN}}``
    is never what a request should carry. That is the case of a secret kept
    in the author's environment variables when someone else runs the
    workflow: the run does not have it, and the request is not sent.
    """
    for reference in VARIABLE_REFERENCE.finditer(written):
        name = reference.group(1)
        value = await store.resolve(name, _NO_VALUE)
        if value is _NO_VALUE or value is None:
            raise _StepFailed(f"{what} refers to {{{{{name}}}}}, which has no value in this run")
        filled.add(_as_filled(value))
    return await store.interpolate(written)


async def _filled_url(store: VariableStore, written: str, filled: set[str]) -> tuple[str, str | None]:
    """The URL with its references filled in, and the path its call
    record keeps (:func:`_recorded_path`).

    A reference the URL starts with is taken as written (it holds an
    address, or its beginning). Any other is one value in a path or a
    query and is percent-encoded, so it cannot add a path segment, a
    query parameter or a fragment of its own.
    """
    out: list[str] = []
    # The same URL with a marker where a variable fills in a path or a
    # query, and in each path segment of a leading value.
    shape: list[str] = []
    marker = f"fimvar{secrets.token_hex(8)}"
    at = 0
    for reference in VARIABLE_REFERENCE.finditer(written):
        name = reference.group(1)
        value = await store.resolve(name, _NO_VALUE)
        if value is _NO_VALUE or value is None:
            raise _StepFailed(f"The URL refers to {{{{{name}}}}}, which has no value in this run")
        text = _as_filled(value)
        filled.add(text)
        out.append(written[at : reference.start()])
        shape.append(written[at : reference.start()])
        if reference.start() == 0:
            out.append(text)
            shape.append(_leading_shape(text, marker))
        else:
            out.append(quote(text, safe=""))
            shape.append(marker)
        at = reference.end()
    out.append(written[at:])
    shape.append(written[at:])
    return "".join(out), _recorded_path("".join(shape), marker)


def _leading_shape(value: str, marker: str) -> str:
    """A leading value with each of its path segments written *marker*.

    Its scheme and host stay: where a request went is no secret, and
    administrators need it.
    """
    try:
        parts = urlsplit(value)
    except ValueError:
        return marker
    if not parts.scheme or not parts.netloc:
        # Not an address of its own: the written URL goes on with it.
        return value if "/" not in value else marker
    path = "/".join(marker if segment else "" for segment in parts.path.split("/"))
    rest = value[len(f"{parts.scheme}://{parts.netloc}{parts.path}") :]
    return f"{parts.scheme}://{parts.netloc}{path}{rest}"


def _recorded_path(shape: str, marker: str) -> str | None:
    """The path of *shape*, each segment a variable filled in (one that
    holds *marker*) written ``***``. ``None`` when it does not parse."""
    try:
        path = httpx.URL(shape).path
    except (httpx.InvalidURL, ValueError, TypeError):
        return None
    return "/".join(MASK if marker in segment else segment for segment in path.split("/"))


async def _filled_body(store: VariableStore, written: str, filled: set[str]) -> str:
    for reference in VARIABLE_REFERENCE.finditer(written):
        name = reference.group(1)
        value = await store.resolve(name, _NO_VALUE)
        if value is _NO_VALUE or value is None:
            raise _StepFailed(
                f"The body refers to {{{{{name}}}}}, which has no value in this run"
            )
        filled.add(_as_filled(value))
    # A JSON body keeps its shape: a value cannot end a string or add a key.
    as_json = await _filled_json_text(store, written)
    return as_json if as_json is not None else await store.interpolate(written)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return (url.scheme, url.host.lower(), url.port)


def _record_target(url: httpx.URL, path: str) -> str:
    """Where a request went, as its call record keeps it: scheme, host,
    port and *path*. No user-info, no query string, no fragment."""
    host = f"[{url.host}]" if ":" in url.host else url.host
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{host}{port}{path}"


def _error_kind(exc: BaseException, timed_out: bool) -> str:
    """What a call record says of a request that did not get an answer."""
    if isinstance(exc, _Refused):
        return exc.kind
    if timed_out or isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, ValueError) and not isinstance(exc, httpx.InvalidURL):
        # The transport's own address check.
        return "blocked_address"
    return type(exc).__name__


def _decoded(raw: bytes, response: httpx.Response) -> Any:
    """The response body: parsed when it is JSON, text otherwise."""
    try:
        text = raw.decode(response.encoding or "utf-8", errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    if "json" in response.headers.get("content-type", "").lower():
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


class HttpRequestExecutor:
    """Send one HTTP request and store the answer.

    Node data: ``method``, ``url``, ``headers`` (``[{name, value}]``),
    ``body``, ``timeout_seconds``, ``max_response_bytes``,
    ``follow_redirects``, ``fail_on_error_status``. The output is
    ``{status_code, headers, body}``; ``status_code``, ``headers`` and
    ``body`` are also readable as variables of their own.
    """

    @staticmethod
    def output_schema() -> list[dict[str, str]]:
        return [
            {"name": "output", "type": "object", "description": "Status code, headers and body"},
            {"name": "status_code", "type": "number", "description": "HTTP status code"},
            {"name": "body", "type": "object", "description": "Response body (parsed if JSON)"},
            {"name": "headers", "type": "object", "description": "Response headers"},
        ]

    async def execute(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        context: ExecutionContext,
    ) -> NodeResult:
        t0 = time.time()
        if (failed := _missing_identity(node, context, t0)) is not None:
            return failed

        # The values the request was filled in with: written ``***`` in
        # what the run keeps of an answer (the error text of a 4xx / 5xx,
        # the previews).
        filled: set[str] = set()

        def failure(error: str) -> NodeResult:
            return NodeResult(
                node_id=node.id,
                status=NodeStatus.FAILED,
                error=error,
                duration_ms=_ms_since(t0),
            )

        if not http_request_enabled():
            return failure(HTTP_REQUEST_DISABLED_DETAIL)

        calls: list[dict[str, Any]] = []
        try:
            status_code, headers, body = await self._send(node, store, calls, filled)
        except _StepFailed as step_failed:
            return failure(step_failed.detail)
        except TimeoutError:
            return failure("The request timed out")
        except httpx.TimeoutException:
            return failure("The request timed out")
        except httpx.HTTPError as exc:
            # The exception's text can hold the URL, which may hold a
            # secret filled in from a variable: only its kind is reported.
            logger.info("HTTP request step %s failed: %s", node.id, type(exc).__name__)
            return failure(f"The request failed ({type(exc).__name__})")
        except ValueError as refused:
            # The transport's own address check (``SSRFSafeTransport``).
            return failure(str(refused))
        except Exception as exc:
            logger.exception("HTTP request step %s failed", node.id)
            return failure(f"HTTP request error: {type(exc).__name__}")
        finally:
            # Also when the step is cancelled or runs out of time.
            _record_calls(calls, node, context)
            # The previews the run keeps of this step and of the steps
            # after it do not show them either.
            context.masked_values.update(filled)

        output = {"status_code": status_code, "headers": headers, "body": body}
        if status_code >= 400 and node.data.get("fail_on_error_status", True):
            preview = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            # Masked before it is cut: a value cut in half would not match.
            return failure(f"HTTP {status_code}: {masked(preview, filled)[:_ERROR_BODY_PREVIEW]}")

        await _store_output(node, store, output)
        await store.set(f"{node.id}.status_code", status_code)
        await store.set(f"{node.id}.headers", headers)
        await store.set(f"{node.id}.body", body)
        preview = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return NodeResult(
            node_id=node.id,
            status=NodeStatus.COMPLETED,
            # A preview, kept with the run: masked like the error text. The
            # body itself, the step's output, is as the other side sent it.
            output=masked(f"HTTP {status_code}\n{preview}", filled)[:500],
            duration_ms=_ms_since(t0),
        )

    async def _send(
        self,
        node: WorkflowNodeDef,
        store: VariableStore,
        calls: list[dict[str, Any]],
        filled: set[str],
    ) -> tuple[int, dict[str, str], Any]:
        """Send the request; return ``(status, headers, body)``.

        Each request that is attempted adds its call record to *calls*, and
        each variable value the request is filled in with is added to
        *filled*.
        """
        data = node.data
        method = str(data.get("method") or "GET").upper()
        if method not in _METHODS:
            raise _StepFailed(f"Unsupported HTTP method: {method}")
        written_url = str(data.get("url") or "").strip()
        if not written_url:
            raise _StepFailed("HTTP Request step has no URL")

        timeout = _bounded(
            data.get("timeout_seconds"), HTTP_DEFAULT_TIMEOUT_SECONDS, HTTP_MAX_TIMEOUT_SECONDS
        )
        max_bytes = int(
            _bounded(
                data.get("max_response_bytes"),
                HTTP_DEFAULT_RESPONSE_BYTES,
                HTTP_MAX_RESPONSE_BYTES,
            )
        )
        follow = bool(data.get("follow_redirects", True))

        url, first_path = await _filled_url(store, written_url, filled)
        headers: dict[str, str] = dict(_OWN_HEADERS)
        # What is left of them once a redirect leaves the first origin.
        cross_origin_headers: dict[str, str] = dict(_OWN_HEADERS)
        for header in data.get("headers") or []:
            if not isinstance(header, dict) or not header.get("name"):
                continue
            name = str(header["name"])
            if name.lower() in HTTP_RESERVED_HEADERS:
                # Refused when the workflow is saved; one stored anyway is
                # not sent. The step sets these from the address and body.
                continue
            written = str(header.get("value") or "")
            value = await _filled_text(store, written, f"The '{name}' header", filled)
            if "\r" in value or "\n" in value:
                raise _StepFailed(f"The '{name}' header may not contain a line break")
            if not value.isascii():
                # The client would refuse it with an encoding error.
                raise _StepFailed(
                    f"The '{name}' header may only contain ASCII characters; "
                    "percent-encode or Base64-encode the value"
                )
            # Header names are not case-sensitive: one given again in
            # another case (refused when the workflow is saved) or one of
            # the step's own replaces the earlier one.
            _drop_header(headers, name)
            headers[name] = value
            if name.lower() in _CROSS_ORIGIN_HEADERS:
                _drop_header(cross_origin_headers, name)
                if not VARIABLE_REFERENCE.search(written):
                    cross_origin_headers[name] = value
                else:
                    # The step's own value goes on in its place.
                    cross_origin_headers.update(
                        (own, v) for own, v in _OWN_HEADERS.items() if own.lower() == name.lower()
                    )

        content: bytes | None = None
        written_body = str(data.get("body") or "")
        if written_body and method not in ("GET", "HEAD"):
            body_text = await _filled_body(store, written_body, filled)
            content = body_text.encode("utf-8")
            if len(content) > HTTP_MAX_REQUEST_BODY_BYTES:
                raise _StepFailed(
                    f"The request body is larger than {HTTP_MAX_REQUEST_BODY_BYTES} bytes"
                )
            if not any(name.lower() == "content-type" for name in headers):
                stripped = body_text.strip()
                if stripped[:1] in ("{", "[") and stripped[-1:] in ("}", "]"):
                    headers["Content-Type"] = "application/json"

        if urlsplit(url).scheme.lower() not in ("http", "https"):
            raise _StepFailed("The URL must start with http:// or https://")

        # One limit for the whole exchange, redirects included.
        async with asyncio.timeout(timeout) as limit:
            async with _client(timeout) as client:
                try:
                    target = httpx.URL(url)
                except httpx.InvalidURL:
                    raise _StepFailed("The URL is not a valid http(s) address") from None
                if target.password:
                    # The client sends the user-info as ``Authorization:
                    # Basic``, which an answer can quote back.
                    filled.add(basic_credentials(target.username, target.password))
                first_origin = _origin(target)
                for hop in range(HTTP_MAX_REDIRECTS + 1):
                    if hop == 0 and first_path is not None:
                        # By where the author's variables stand in the URL.
                        path = first_path
                    else:
                        # The other side's ``Location``. A relative one keeps
                        # the path it is joined to, so the values are
                        # looked for in it.
                        path = masked(target.path, filled)
                    call: dict[str, Any] = {
                        "request_method": method,
                        "request_url": _record_target(target, path),
                        "success": False,
                    }
                    hop_started = time.monotonic()
                    try:
                        await _check_address(target)
                        # A request of its own for every hop: the transport
                        # rewrites the one it sends (it pins the address), so
                        # the next address is worked out from *target*, never
                        # from a request that was sent.
                        try:
                            request = client.build_request(
                                method, target, headers=headers, content=content
                            )
                        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
                            raise _Refused(
                                "The URL is not a valid http(s) address", "invalid_url"
                            ) from None
                        response = await client.send(request, stream=True)
                    except BaseException as not_answered:
                        call["error_message"] = _error_kind(not_answered, limit.expired())
                        call["response_time_ms"] = _ms_between(hop_started)
                        calls.append(call)
                        raise
                    try:
                        call["response_status"] = response.status_code
                        location = response.headers.get("location")
                        if not (follow and location and response.status_code in _REDIRECTS):
                            raw = (
                                b""
                                if method == "HEAD"
                                else await _read_capped(response, max_bytes)
                            )
                            call["success"] = response.status_code < 400
                            return (
                                response.status_code,
                                # Without the cookies the other side set:
                                # they are session secrets, and the step's
                                # headers are a variable of the run.
                                {
                                    k.lower(): v
                                    for k, v in response.headers.items()
                                    if k.lower() not in ("set-cookie", "set-cookie2")
                                },
                                _decoded(raw, response),
                            )
                        call["success"] = True
                        try:
                            target = target.join(location)
                        except httpx.InvalidURL:
                            raise _StepFailed("The redirect leads to an invalid address") from None
                        if response.status_code == 303 or (
                            response.status_code in (301, 302) and method == "POST"
                        ):
                            # As browsers do: the answer is fetched with GET.
                            if method != "HEAD":
                                method = "GET"
                            content = None
                            headers = {
                                k: v for k, v in headers.items() if k.lower() != "content-type"
                            }
                        if _origin(target) != first_origin:
                            if content is not None:
                                raise _StepFailed(
                                    "The request was redirected to another site and has a body; "
                                    "the body is not sent on. Use the final address in the step."
                                )
                            # What the author wrote goes to the address the
                            # author wrote, not to wherever it points next.
                            headers = dict(cross_origin_headers)
                    except BaseException as cut_short:
                        if not call["success"]:
                            # The answer came but was not read to its end.
                            call["error_message"] = _error_kind(cut_short, limit.expired())
                        raise
                    finally:
                        call["response_time_ms"] = _ms_between(hop_started)
                        calls.append(call)
                        await response.aclose()
        raise _StepFailed(f"Too many redirects (more than {HTTP_MAX_REDIRECTS})")


def _drop_header(headers: dict[str, str], name: str) -> None:
    for given in [given for given in headers if given.lower() == name.lower()]:
        del headers[given]


def _ms_between(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _record_calls(
    calls: list[dict[str, Any]], node: WorkflowNodeDef, context: ExecutionContext
) -> None:
    """Write the call records of one execution, without making it wait.

    In a task of its own: the step's answer does not wait for the
    database, and a step that was cancelled still leaves its records. A
    record that cannot be written is logged and dropped by the recorder.
    A context built by hand (no run service) leaves none.
    """
    if not calls or context.call_context is None:
        return
    from fim_one.core.assembly.calls import call_recorder
    from fim_one.core.utils import spawn_background

    try:
        record = call_recorder(_step_call_context(node, context), kind="http")

        async def write() -> None:
            for call in calls:
                await record(connector_name=_RECORD_NAME, action_name=node.id, **call)

        spawn_background(write(), name=f"http-call-records-{node.id}")
    except Exception as exc:
        logger.warning("Could not record the calls of HTTP step %s: %s", node.id, type(exc).__name__)


def _bounded(raw: Any, default: float, maximum: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, maximum)


async def _read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """The response body, or a failure once it is longer than *max_bytes*."""
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise _Refused(
            f"The response is larger than the step's limit of {max_bytes} bytes",
            "response_too_large",
        )
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_bytes:
            raise _Refused(
                f"The response is larger than the step's limit of {max_bytes} bytes",
                "response_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks)
