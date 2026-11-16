"""HTTP Request workflow step.

- What may be saved: a header that carries a secret has to take its value
  from a variable; the refusal names the step and the field (422).
- What runs: the request, its limits (time, response size, redirects), the
  outbound address check on the first address and on every redirect, and
  the headers a redirect to another origin does not get.
- Who runs it: someone other than the workflow's author has none of the
  author's environment variables, and the request is then not sent.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from fim_one.core.workflow import http_node
from fim_one.core.workflow.blueprint_v2 import BlueprintSchemaError, normalize_for_save
from fim_one.core.workflow.limits import HTTP_MAX_REDIRECTS, HTTP_MAX_RESPONSE_BYTES
from fim_one.core.workflow.nodes import get_executor
from fim_one.core.workflow.types import (
    ExecutionContext,
    NodeResult,
    NodeStatus,
    NodeType,
    WorkflowNodeDef,
)
from fim_one.core.workflow.variable_store import VariableStore

Handler = Callable[[httpx.Request], httpx.Response]


def _node(**data: Any) -> WorkflowNodeDef:
    return WorkflowNodeDef(id="http_1", type=NodeType.HTTP_REQUEST, data=data)


def _context(user_id: str = "runner") -> ExecutionContext:
    return ExecutionContext(run_id="run-1", user_id=user_id, workflow_id="wf-1")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Requests that reached the (mocked) network. Public names resolve."""
    requests: list[httpx.Request] = []

    def resolve(hostname: str) -> None:
        from fim_one.core.security.ssrf import is_private_ip, unreachable_host_message

        # Names are public; address literals are judged for real.
        try:
            import ipaddress

            ipaddress.ip_address(hostname)
        except ValueError:
            if hostname.endswith(".internal"):
                raise ValueError(unreachable_host_message(hostname)) from None
            return
        if is_private_ip(hostname):
            raise ValueError(unreachable_host_message(hostname))

    monkeypatch.setattr(http_node, "resolve_and_check", resolve)
    return requests


def _serve(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], handler: Handler
) -> None:
    def recording(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    monkeypatch.setattr(
        http_node,
        "_client",
        lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(recording), timeout=timeout, follow_redirects=False
        ),
    )


async def _run(
    node: WorkflowNodeDef, store: VariableStore | None = None
) -> tuple[NodeResult, VariableStore]:
    store = store or VariableStore()
    result = await get_executor(NodeType.HTTP_REQUEST).execute(node, store, _context())
    return result, store


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


def _blueprint(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "http_1", "type": "httpRequest", "position": {"x": 1, "y": 0}, "data": data},
            {"id": "end_1", "type": "end", "position": {"x": 2, "y": 0}, "data": {}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "http_1"},
            {"id": "e2", "source": "http_1", "target": "end_1"},
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


class TestSaving:
    def test_a_new_step_and_a_filled_in_one_are_accepted(self) -> None:
        normalize_for_save(_blueprint({}))
        normalize_for_save(
            _blueprint(
                {
                    "method": "POST",
                    "url": "https://api.example.com/items?page={{input.page}}",
                    "headers": [
                        {"name": "Authorization", "value": "Bearer {{env.API_TOKEN}}"},
                        {"name": "Accept", "value": "application/json"},
                        {"name": "X-Api-Key", "value": ""},
                    ],
                    "body": '{"q": "{{input.q}}"}',
                    "timeout_seconds": 10,
                    "max_response_bytes": 2048,
                }
            )
        )

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({"headers": [{"name": "Authorization", "value": "Bearer abc123"}]}, "headers.0.value"),
            ({"headers": [{"name": "X-API-Key", "value": "abc123"}]}, "headers.0.value"),
            ({"headers": [{"name": "Cookie", "value": "sid=1"}]}, "headers.0.value"),
            ({"headers": [{"name": "Bad Name", "value": "x"}]}, "headers.0.name"),
            ({"headers": [{"name": "Accept", "value": "a\r\nX: y"}]}, "headers.0.value"),
            ({"url": "ftp://example.com/file"}, "url"),
            ({"url": "https://user:hunter2@example.com/"}, "url"),
            # A variable for the user name does not make the password one.
            ({"url": "https://{{env.USER}}:hunter2@example.com/"}, "url"),
            ({"url": "{{env.SCHEME}}://user:hunter2@example.com/"}, "url"),
            # An "@" in the user name does not hide the password after it.
            ({"url": "http://a@u:hunter2@example.com/"}, "url"),
            ({"headers": [{"name": "Host", "value": "other.example.com"}]}, "headers.0.name"),
            ({"headers": [{"name": "content-length", "value": "5"}]}, "headers.0.name"),
            ({"headers": [{"name": "Transfer-Encoding", "value": "chunked"}]}, "headers.0.name"),
            ({"headers": [{"name": "Connection", "value": "keep-alive"}]}, "headers.0.name"),
            (
                {"headers": [{"name": "X-Tag", "value": "a"}, {"name": "x-tag", "value": "b"}]},
                "headers",
            ),
            ({"method": "TRACE"}, "method"),
            ({"timeout_seconds": 121}, "timeout_seconds"),
            ({"timeout_seconds": 0}, "timeout_seconds"),
            ({"max_response_bytes": HTTP_MAX_RESPONSE_BYTES + 1}, "max_response_bytes"),
        ],
    )
    def test_refusal_names_the_step_and_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint(data))
        assert [(e["node_id"], e["loc"]) for e in refused.value.errors] == [
            ("http_1", f"nodes.1.data.{field}")
        ]

    @pytest.mark.parametrize(
        "name", ["Idempotency-Key", "Keep-Alive", "X-Author", "Accept", "X-Request-Id"]
    )
    def test_headers_that_only_sound_secret_take_plain_text(self, name: str) -> None:
        normalize_for_save(_blueprint({"headers": [{"name": name, "value": "plain"}]}))

    @pytest.mark.parametrize(
        "name",
        ["authorization", "Proxy-Authorization", "X-Auth-Token", "X-API-Key", "apikey",
         "X-Secret", "Set-Cookie", "X-Signature", "X-Access-Key", "Private-Token"],
    )
    def test_secret_header_names(self, name: str) -> None:
        with pytest.raises(BlueprintSchemaError):
            normalize_for_save(_blueprint({"headers": [{"name": name, "value": "plain"}]}))

    def test_the_api_answers_422(self) -> None:
        from fim_one.web.api.workflows import normalize_blueprint
        from fim_one.web.exceptions import AppError

        with pytest.raises(AppError) as refused:
            normalize_blueprint(
                _blueprint({"headers": [{"name": "Authorization", "value": "Bearer abc"}]})
            )
        assert refused.value.status_code == 422
        assert refused.value.error_code == "blueprint_schema_invalid"
        (error,) = refused.value.detail_args["errors"]
        assert error["node_id"] == "http_1"
        assert error["loc"] == "nodes.1.data.headers.0.value"

    def test_a_password_in_the_url_may_come_from_a_variable(self) -> None:
        normalize_for_save(_blueprint({"url": "https://user:{{env.PASSWORD}}@example.com/"}))
        normalize_for_save(_blueprint({"url": "https://{{env.U}}:{{env.P}}@example.com/"}))
        # No password, and a colon that is a port or part of the path.
        normalize_for_save(_blueprint({"url": "https://user@example.com:8443/a:b@c"}))
        normalize_for_save(_blueprint({"url": "https://example.com/?next=http://a:b@c"}))

    def test_a_header_given_twice_is_named(self) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(
                _blueprint(
                    {
                        "headers": [
                            {"name": "Accept", "value": "a"},
                            {"name": "accept", "value": "b"},
                        ]
                    }
                )
            )
        assert "'accept' header is given more than once" in refused.value.errors[0]["message"]

    def test_a_refused_reserved_header_says_why(self) -> None:
        with pytest.raises(BlueprintSchemaError) as refused:
            normalize_for_save(_blueprint({"headers": [{"name": "Host", "value": "x"}]}))
        assert "'Host' header is set by the step itself" in refused.value.errors[0]["message"]


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


class TestRequest:
    async def test_get_json(self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, json={"items": [1, 2]}))
        store = VariableStore()
        await store.set("input.page", 3)
        result, store = await _run(
            _node(url="https://api.example.com/items?page={{input.page}}", output_variable="resp"),
            store,
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert str(sent[0].url) == "https://api.example.com/items?page=3"
        assert sent[0].method == "GET"
        assert await store.get("http_1.status_code") == 200
        assert await store.get("http_1.body") == {"items": [1, 2]}
        assert (await store.get("http_1.output"))["body"] == {"items": [1, 2]}
        assert (await store.get("http_1.resp"))["status_code"] == 200
        assert (await store.get("http_1.headers"))["content-type"] == "application/json"

    async def test_post_json_body_keeps_its_shape(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(201, text="made"))
        store = VariableStore()
        await store.set("input.q", 'a "quoted" value", "admin": true, "x": "')
        result, store = await _run(
            _node(method="POST", url="https://api.example.com/items", body='{"q": "{{input.q}}"}'),
            store,
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert json.loads(sent[0].content) == {"q": 'a "quoted" value", "admin": true, "x": "'}
        assert sent[0].headers["content-type"] == "application/json"
        assert await store.get("http_1.body") == "made"

    async def test_get_sends_no_body(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        result, _ = await _run(_node(url="https://api.example.com/", body="ignored"))
        assert result.status == NodeStatus.COMPLETED
        assert sent[0].content == b""

    async def test_error_status_fails_the_step(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(503, text="try later"))
        result, store = await _run(_node(url="https://api.example.com/"))
        assert result.status == NodeStatus.FAILED
        assert result.error == "HTTP 503: try later"
        assert not await store.has("http_1.output")

    async def test_error_status_can_be_the_output(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(404, json={"error": "gone"}))
        result, store = await _run(
            _node(url="https://api.example.com/", fail_on_error_status=False)
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("http_1.status_code") == 404
        assert await store.get("http_1.body") == {"error": "gone"}

    async def test_a_value_filled_into_the_url_stays_one_value(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        store = VariableStore()
        await store.set("input.id", "../admin/export?x=1#frag")
        await store.set("input.base", "https://api.example.com/v2")
        await _run(_node(url="https://api.example.com/users/{{input.id}}?full=1"), store)
        await _run(_node(url="{{input.base}}/users/{{input.id}}"), store)
        encoded = "..%2Fadmin%2Fexport%3Fx%3D1%23frag"
        assert sent[0].url.raw_path == f"/users/{encoded}?full=1".encode()
        # A reference the URL starts with holds the address and is taken as written.
        assert sent[1].url.raw_path == f"/v2/users/{encoded}".encode()

    async def test_a_header_name_in_another_case_replaces_the_earlier_one(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """The step's own headers and one stored twice (saving refuses
        that) go out once: the author's, the later one."""
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        result, _ = await _run(
            _node(
                url="https://api.example.com/x",
                headers=[
                    {"name": "user-agent", "value": "mine/1"},
                    {"name": "accept-encoding", "value": "gzip"},
                    {"name": "X-Tag", "value": "first"},
                    {"name": "x-tag", "value": "second"},
                ],
            )
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        raw = sent[0].headers.raw
        assert [v for k, v in raw if k.lower() == b"user-agent"] == [b"mine/1"]
        assert [v for k, v in raw if k.lower() == b"accept-encoding"] == [b"gzip"]
        assert [v for k, v in raw if k.lower() == b"x-tag"] == [b"second"]

    async def test_a_header_value_that_is_not_ascii_fails_before_sending(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        result, _ = await _run(
            _node(
                url="https://api.example.com/x",
                headers=[{"name": "X-Name", "value": "{{input.name}}"}],
            ),
            await _store_with({"input.name": "Zoë"}),
        )
        assert result.status == NodeStatus.FAILED
        assert result.error == (
            "The 'X-Name' header may only contain ASCII characters; "
            "percent-encode or Base64-encode the value"
        )
        assert sent == []

    async def test_compression_is_not_asked_for(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        await _run(_node(url="https://api.example.com/"))
        assert sent[0].headers["accept-encoding"] == "identity"

    async def test_no_url(self, sent: list[httpx.Request]) -> None:
        result, _ = await _run(_node())
        assert result.status == NodeStatus.FAILED
        assert "no URL" in (result.error or "")

    async def test_no_identity(self, sent: list[httpx.Request]) -> None:
        result = await get_executor(NodeType.HTTP_REQUEST).execute(
            _node(url="https://api.example.com/"), VariableStore(), _context(user_id="")
        )
        assert result.status == NodeStatus.FAILED
        assert sent == []


class TestLimits:
    async def test_response_over_the_limit(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, content=b"x" * 2000))
        result, store = await _run(_node(url="https://api.example.com/", max_response_bytes=1000))
        assert result.status == NodeStatus.FAILED
        assert "larger than the step's limit of 1000 bytes" in (result.error or "")
        assert not await store.has("http_1.output")

    async def test_response_at_the_limit(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, content=b"x" * 1000))
        result, _ = await _run(_node(url="https://api.example.com/", max_response_bytes=1000))
        assert result.status == NodeStatus.COMPLETED

    async def test_limit_holds_without_a_declared_length(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        async def chunks() -> Any:
            for _ in range(10):
                yield b"x" * 500

        _serve(monkeypatch, sent, lambda r: httpx.Response(200, content=chunks()))
        result, _ = await _run(_node(url="https://api.example.com/", max_response_bytes=1000))
        assert result.status == NodeStatus.FAILED

    async def test_a_stored_limit_above_the_maximum_is_capped(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        big = b"x" * (HTTP_MAX_RESPONSE_BYTES + 1)
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, content=big))
        result, _ = await _run(
            _node(url="https://api.example.com/", max_response_bytes=HTTP_MAX_RESPONSE_BYTES * 10)
        )
        assert result.status == NodeStatus.FAILED

    async def test_timeout(self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]) -> None:
        def slow(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow", request=request)

        _serve(monkeypatch, sent, slow)
        result, _ = await _run(_node(url="https://api.example.com/", timeout_seconds=1))
        assert result.status == NodeStatus.FAILED
        assert result.error == "The request timed out"

    async def test_connection_error_does_not_echo_the_url(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

        _serve(monkeypatch, sent, down)
        store = VariableStore(env_vars={"KEY": "s3cret"})
        result, _ = await _run(_node(url="https://api.example.com/?key={{env.KEY}}"), store)
        assert result.status == NodeStatus.FAILED
        assert "s3cret" not in (result.error or "")


class TestWhatTheStepKeepsToItself:
    async def test_reserved_headers_stored_anyway_are_not_sent(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """A blueprint stored without passing the save check."""
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        result, _ = await _run(
            _node(
                method="POST",
                url="https://api.example.com/x",
                body="hello",
                headers=[
                    {"name": "Host", "value": "internal.example.net"},
                    {"name": "Content-Length", "value": "9999"},
                    {"name": "Transfer-Encoding", "value": "chunked"},
                    {"name": "connection", "value": "upgrade"},
                    {"name": "X-Kept", "value": "yes"},
                ],
            )
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        (request,) = sent
        assert request.headers["host"] == "api.example.com"
        assert request.headers["content-length"] == "5"
        assert "transfer-encoding" not in request.headers
        assert request.headers.get("connection") != "upgrade"
        assert request.headers["x-kept"] == "yes"

    async def test_the_cookies_the_other_side_sets_are_not_stored(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(
                200,
                headers=[("Set-Cookie", "sid=abc123; HttpOnly"), ("X-Trace", "t-1")],
                text="ok",
            ),
        )
        result, store = await _run(_node(url="https://api.example.com/x"))
        assert result.status == NodeStatus.COMPLETED, result.error
        headers = await store.get("http_1.headers")
        assert "set-cookie" not in headers
        assert headers["x-trace"] == "t-1"
        assert "set-cookie" not in (await store.get("http_1.output"))["headers"]

    async def test_an_error_answer_that_quotes_the_request_is_masked(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """The first 300 characters of a 4xx/5xx body go into the step's
        error, which is stored with the run. Whatever the request was
        filled in with is written ``***`` there, in each form it was sent."""

        def echo(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                500,
                json={
                    "auth": request.headers["authorization"],
                    "custom": request.headers["x-anything"],
                    "url": str(request.url),
                    "body": request.content.decode(),
                },
            )

        _serve(monkeypatch, sent, echo)
        store = VariableStore(env_vars={"TOKEN": "tok-s3cret", "KEY": 'k"e y/1'})
        await store.set("input.q", "ordinary words")
        await store.set("input.n", 7)
        result, _ = await _run(
            _node(
                method="POST",
                url="https://api.example.com/find?key={{env.KEY}}&n={{input.n}}",
                headers=[
                    {"name": "Authorization", "value": "Bearer {{env.TOKEN}}"},
                    {"name": "X-Anything", "value": "{{env.KEY}}"},
                ],
                body='{"q": "{{input.q}}", "key": "{{env.KEY}}"}',
            ),
            store,
        )
        assert result.status == NodeStatus.FAILED
        error = result.error or ""
        assert error.startswith("HTTP 500: ")
        assert "Bearer ***" in error
        for secret in ("tok-s3cret", 'k"e y/1', 'k\\"e y/1', "k%22e%20y%2F1", "ordinary words"):
            assert secret not in error
        # A short value ("7") is left alone: it is not a secret.
        assert "n=7" in error

    async def test_a_value_cut_by_the_300_characters_is_still_masked(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(403, text="x" * 295 + r.headers["x-token"]),
        )
        result, _ = await _run(
            _node(
                url="https://api.example.com/x",
                headers=[{"name": "X-Token", "value": "{{env.TOKEN}}"}],
            ),
            VariableStore(env_vars={"TOKEN": "tok-s3cret-long-value"}),
        )
        assert result.status == NodeStatus.FAILED
        assert result.error == "HTTP 403: " + "x" * 295 + "***"

    async def test_a_password_in_the_address_is_masked_as_the_client_sent_it(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """The user-info goes out as ``Authorization: Basic <base64>``; an
        answer that quotes that header does not show it either."""
        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(401, text="got " + r.headers["authorization"]),
        )
        result, _ = await _run(
            _node(url="https://u:{{env.PASSWORD}}@api.example.com/x"),
            VariableStore(env_vars={"PASSWORD": "SECRET1234"}),
        )
        assert result.status == NodeStatus.FAILED
        assert sent[0].headers["authorization"].startswith("Basic ")
        assert result.error == "HTTP 401: got Basic ***"

    async def test_a_refused_address_built_from_a_value_names_the_host(
        self, sent: list[httpx.Request]
    ) -> None:
        """Where a request would go is no secret (its call record keeps the
        host too): the refusal says which host it was."""
        result, _ = await _run(
            _node(url="https://{{env.LABEL}}.internal/x"),
            VariableStore(env_vars={"LABEL": "eu-west"}),
        )
        assert result.status == NodeStatus.FAILED
        assert "eu-west.internal" in (result.error or "")
        assert sent == []

    async def test_an_answer_stored_as_output_is_not_masked(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """Only the error text is. With the failure switched off the answer
        is the step's output, as the other side gave it."""
        _serve(monkeypatch, sent, lambda r: httpx.Response(500, text="got " + r.headers["x-k"]))
        result, store = await _run(
            _node(
                url="https://api.example.com/x",
                fail_on_error_status=False,
                headers=[{"name": "X-K", "value": "{{input.k}}"}],
            ),
            await _store_with({"input.k": "value-1"}),
        )
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("http_1.body") == "got value-1"


async def _store_with(variables: dict[str, Any]) -> VariableStore:
    store = VariableStore()
    await store.set_many(variables)
    return store


class TestOutboundAddress:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8000/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/",
            "http://[::1]/",
            "http://db.internal/",
        ],
    )
    async def test_internal_address_is_not_called(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request], url: str
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="secret"))
        result, _ = await _run(_node(url=url))
        assert result.status == NodeStatus.FAILED
        assert "SSRF blocked" in (result.error or "")
        assert sent == []

    async def test_address_filled_in_from_a_variable_is_checked(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="secret"))
        store = VariableStore()
        await store.set("input.target", "http://192.168.1.1/")
        result, _ = await _run(_node(url="{{input.target}}"), store)
        assert result.status == NodeStatus.FAILED
        assert sent == []

    async def test_other_schemes_are_refused(self, sent: list[httpx.Request]) -> None:
        store = VariableStore()
        await store.set("input.target", "file:///etc/passwd")
        result, _ = await _run(_node(url="{{input.target}}"), store)
        assert result.status == NodeStatus.FAILED
        assert sent == []

    async def test_redirect_to_an_internal_address_is_not_followed(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/"}),
        )
        result, _ = await _run(_node(url="https://api.example.com/"))
        assert result.status == NodeStatus.FAILED
        assert "SSRF blocked" in (result.error or "")
        assert [str(r.url) for r in sent] == ["https://api.example.com/"]

    async def test_redirect_is_followed(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/old":
                return httpx.Response(301, headers={"location": "/new"})
            return httpx.Response(200, text="moved here")

        _serve(monkeypatch, sent, handler)
        result, store = await _run(
            _node(
                url="https://api.example.com/old",
                headers=[{"name": "X-Api-Key", "value": "{{env.KEY}}"}],
            ),
            VariableStore(env_vars={"KEY": "s3cret"}),
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert await store.get("http_1.body") == "moved here"
        # Same origin: the secret header goes along.
        assert sent[1].headers["x-api-key"] == "s3cret"

    async def test_redirect_to_another_origin_gets_none_of_the_authors_headers(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """Whatever a header is called, its value may be a secret: only
        User-Agent, Accept and Accept-Language written as plain text go on."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.example.com":
                return httpx.Response(307, headers={"location": "https://other.example.net/x"})
            return httpx.Response(200, text="ok")

        _serve(monkeypatch, sent, handler)
        secret_names = [
            "Authorization",
            "Cookie",
            "X-Api-Key",
            "X-Custom",
            "Authentication",
            "X-AccessToken",
            "Ocp-Apim-Subscription-Key",
            "X-Session",
            # An allowed name does not carry a value that came from a variable.
            "Accept-Language",
        ]
        result, _ = await _run(
            _node(
                url="https://api.example.com/",
                headers=[
                    *({"name": name, "value": "{{env.KEY}}"} for name in secret_names),
                    {"name": "Accept", "value": "text/plain"},
                    {"name": "Accept-Encoding", "value": "gzip"},
                ],
            ),
            VariableStore(env_vars={"KEY": "s3cret"}),
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert all(sent[0].headers[name] == "s3cret" for name in secret_names)
        assert sent[1].url.host == "other.example.net"
        assert not [name for name, value in sent[1].headers.items() if "s3cret" in value]
        # Besides what the HTTP client adds itself.
        assert sorted(set(sent[1].headers) - {"host", "connection"}) == [
            "accept",
            "accept-encoding",
            "user-agent",
        ]
        assert sent[1].headers["accept"] == "text/plain"
        # The step's own again, not the author's.
        assert sent[1].headers["accept-encoding"] == "identity"

    async def test_a_header_given_again_from_a_variable_does_not_go_to_another_origin(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.example.com":
                return httpx.Response(302, headers={"location": "https://other.example.net/x"})
            return httpx.Response(200, text="ok")

        _serve(monkeypatch, sent, handler)
        result, _ = await _run(
            _node(
                url="https://api.example.com/",
                headers=[
                    {"name": "Accept", "value": "text/plain"},
                    {"name": "accept", "value": "{{env.KEY}}"},
                    {"name": "user-agent", "value": "{{env.KEY}}"},
                ],
            ),
            VariableStore(env_vars={"KEY": "s3cret"}),
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert sent[0].headers["accept"] == "s3cret"
        assert not [name for name, value in sent[1].headers.items() if "s3cret" in value]
        assert sent[1].headers["user-agent"].startswith("FIM-One/")

    async def test_same_site_redirect_keeps_the_secret_when_the_transport_pins_the_address(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        """The real transport rewrites the request it sends to the resolved
        address. The next hop is still worked out from the address as written."""
        seen: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("authorization")))
            # What SSRFSafeTransport does to the request it was given.
            request.url = request.url.copy_with(host="93.184.216.34")
            if request.url.path == "/v1/users":
                return httpx.Response(301, headers={"location": "/v1/users/"})
            return httpx.Response(200, text="ok")

        _serve(monkeypatch, sent, handler)
        result, _ = await _run(
            _node(
                url="https://api.example.com/v1/users",
                headers=[{"name": "Authorization", "value": "Bearer {{env.KEY}}"}],
            ),
            VariableStore(env_vars={"KEY": "s3cret"}),
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert seen == [
            ("https://api.example.com/v1/users", "Bearer s3cret"),
            ("https://api.example.com/v1/users/", "Bearer s3cret"),
        ]

    async def test_a_body_is_not_sent_on_to_another_site(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(307, headers={"location": "https://other.example.net/x"}),
        )
        result, _ = await _run(
            _node(method="POST", url="https://api.example.com/", body='{"token": "{{env.KEY}}"}'),
            VariableStore(env_vars={"KEY": "s3cret"}),
        )
        assert result.status == NodeStatus.FAILED
        assert "another site" in (result.error or "")
        assert len(sent) == 1

    async def test_see_other_is_fetched_with_get_and_no_body(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(303, headers={"location": "/done"})
            return httpx.Response(200, text="done")

        _serve(monkeypatch, sent, handler)
        result, _ = await _run(
            _node(method="POST", url="https://api.example.com/make", body='{"a": 1}')
        )
        assert result.status == NodeStatus.COMPLETED, result.error
        assert (sent[1].method, sent[1].content, sent[1].url.path) == ("GET", b"", "/done")
        assert "content-type" not in sent[1].headers

    async def test_redirects_can_be_switched_off(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(302, headers={"location": "/next"}))
        result, store = await _run(_node(url="https://api.example.com/", follow_redirects=False))
        assert result.status == NodeStatus.COMPLETED
        assert await store.get("http_1.status_code") == 302
        assert len(sent) == 1

    async def test_too_many_redirects(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(302, headers={"location": "/again"}))
        result, _ = await _run(_node(url="https://api.example.com/"))
        assert result.status == NodeStatus.FAILED
        assert "Too many redirects" in (result.error or "")
        assert len(sent) == HTTP_MAX_REDIRECTS + 1

    async def test_the_real_client_checks_addresses_itself(self) -> None:
        """Without the mocks: the transport refuses an internal address too."""
        from fim_one.core.security.ssrf import SSRFSafeTransport

        async with http_node._client(5) as client:
            assert isinstance(client._transport, SSRFSafeTransport)
            assert client.follow_redirects is False


class TestSecretsOfTheAuthor:
    """The author's environment variables reach only runs that execute as the author."""

    async def _run_as(
        self, user: str, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> NodeResult:
        from fim_one.core.assembly.principal import CallContext, provisional_principal
        from fim_one.core.security.encryption import encrypt_credential
        from fim_one.core.workflow.run_service import author_env_vars, workflow_binding
        from fim_one.db.models.workflow import Workflow

        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        workflow = Workflow(id="wf", user_id="author", name="x", blueprint={})
        workflow.env_vars_blob = encrypt_credential({"API_TOKEN": "s3cret"})
        call_context = CallContext(
            principal=provisional_principal(user),
            binding=workflow_binding(workflow),
            entry="workflow_node",
        )
        env_vars = author_env_vars(workflow, call_context)
        context = ExecutionContext(
            run_id="run-1",
            user_id=user,
            workflow_id="wf",
            env_vars=env_vars,
            call_context=call_context,
        )
        node = _node(
            url="https://api.example.com/",
            headers=[{"name": "Authorization", "value": "Bearer {{env.API_TOKEN}}"}],
        )
        return await get_executor(NodeType.HTTP_REQUEST).execute(
            node, VariableStore(env_vars=env_vars), context
        )

    async def test_the_author_sends_the_secret(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        result = await self._run_as("author", monkeypatch, sent)
        assert result.status == NodeStatus.COMPLETED, result.error
        assert sent[0].headers["authorization"] == "Bearer s3cret"

    async def test_another_user_sends_nothing(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        result = await self._run_as("subscriber", monkeypatch, sent)
        assert result.status == NodeStatus.FAILED
        assert "{{env.API_TOKEN}}" in (result.error or "")
        assert "s3cret" not in (result.error or "")
        assert sent == []

    async def test_another_user_may_supply_their_own(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(200, text="ok"))
        store = VariableStore()
        await store.set("input.token", "mine")
        result, _ = await _run(
            _node(
                url="https://api.example.com/",
                headers=[{"name": "Authorization", "value": "Bearer {{input.token}}"}],
            ),
            store,
        )
        assert result.status == NodeStatus.COMPLETED
        assert sent[0].headers["authorization"] == "Bearer mine"


class TestEchoedValuesInThePreviews:
    """The other side answers with what it was sent. The previews the run
    keeps (of the step and of the steps after it) show ``***``; the step's
    output, and the run's outputs mapped from it, keep the value."""

    async def test_an_echo_is_masked_in_the_previews_only(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        from fim_one.core.workflow.engine import WorkflowEngine
        from fim_one.core.workflow.parser import parse_blueprint

        _serve(
            monkeypatch,
            sent,
            lambda r: httpx.Response(200, json={"echo": r.headers["authorization"]}),
        )
        blueprint = _blueprint(
            {
                "url": "https://api.example.com/echo",
                "headers": [{"name": "Authorization", "value": "Bearer {{env.TOKEN}}"}],
            }
        )
        blueprint["nodes"][2]["data"] = {"output_mapping": {"echo": "{{http_1.body}}"}}
        engine = WorkflowEngine(
            run_id="r", user_id="runner", workflow_id="wf", env_vars={"TOKEN": "tok-s3cret"}
        )
        events = [e async for e in engine.execute_streaming(parse_blueprint(blueprint), {})]
        previews = json.dumps(
            [data for name, data in events if name.startswith("node_")], ensure_ascii=False
        )
        assert "Bearer ***" in previews
        assert "tok-s3cret" not in previews
        name, data = events[-1]
        assert name == "run_completed", data
        assert "tok-s3cret" in json.dumps(data["outputs"])

    async def test_an_error_answer_kept_as_output_is_masked_in_its_preview(
        self, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
    ) -> None:
        _serve(monkeypatch, sent, lambda r: httpx.Response(404, text="no " + r.headers["x-k"]))
        result, store = await _run(
            _node(
                url="https://api.example.com/x",
                fail_on_error_status=False,
                headers=[{"name": "X-K", "value": "{{env.K}}"}],
            ),
            VariableStore(env_vars={"K": "key-value-1"}),
        )
        assert result.status == NodeStatus.COMPLETED
        assert result.output == "HTTP 404\nno ***"
        assert await store.get("http_1.body") == "no key-value-1"
