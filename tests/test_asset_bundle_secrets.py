"""What an asset bundle recognises as a secret, and what it does with it.

The rules one by one on the functions of
:mod:`fim_one.web.services.asset_bundle`, then an export and an import
through the endpoints with a secret planted in every field that has one.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from fim_one.core.security.encryption import encrypt_credential
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.skill import Skill
from fim_one.db.models.workflow import Workflow
from fim_one.web.services.asset_bundle import (
    REMOVED,
    _carried_auth_config,
    _clean_mcp_launch,
    _clean_text,
    _Found,
    _name_tier,
    _redact,
    _scrub,
    _secret_shaped,
    _suspicious,
)
from tests.audit.harness import World, backends, world  # noqa: F401

pytestmark = pytest.mark.timeout(120)

TOKEN = "sk-live-0123456789abcdef0123"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
SLACK_HOOK = "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXXXXXXXXXX"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _id() -> str:
    return str(uuid.uuid4())


class TestAVariableIsNotALiteral:
    def test_one_variable_is_a_reference_and_stays(self) -> None:
        assert _clean_text("authorization", "{{secrets.token}}") == ("{{secrets.token}}", False)
        assert _clean_text("authorization", "  {{ token }} ") == ("  {{ token }} ", False)

    def test_a_literal_between_two_variables_is_judged(self) -> None:
        assert _clean_text("note", "{{a}} " + TOKEN + " {{b}}") == ("", True)
        assert _clean_text("authorization", "{{a}} hunter2 {{b}}") == ("", True)

    def test_a_variable_next_to_plain_text_stays(self) -> None:
        text = "Hello {{input.name}}, order {{input.id}}"
        assert _clean_text("greeting", text) == (text, False)


class TestNames:
    @pytest.mark.parametrize(
        "name",
        [
            "password",
            "passwd",
            "pwd",
            "pw",
            "secret",
            "client_secret",
            "token",
            "auth_token",
            "api_key",
            "apiKey",
            "x-api-key",
            "access_key",
            "private_key",
            "Authorization",
            "cookie",
            "passphrase",
            "credential",
            "X-Auth-Token",
        ],
    )
    def test_a_strong_name(self, name: str) -> None:
        assert _name_tier(name) == "strong"

    @pytest.mark.parametrize(
        "name",
        [
            "signature",
            "sig",
            "sig_figs",
            "jwt",
            "pass",
            "pass_rate",
            "sessionid",
            "pem",
            "cert",
            "signing_cert",
            "hmac",
            "otp",
            "pin",
            "webhook",
            "webhook_url",
            "database_url",
            "DATABASE_URL",
            "db_uri",
            "key",
        ],
    )
    def test_a_weak_name(self, name: str) -> None:
        assert _name_tier(name) == "weak"

    @pytest.mark.parametrize(
        "name",
        [
            "cert_path",
            "pin_enabled",
            "token_url",
            "passenger",
            "bypass",
            "signal",
            "page",
            "base_url",
            "header_name",
            "max_tokens",
        ],
    )
    def test_not_a_secret_name(self, name: str) -> None:
        assert _name_tier(name) is None

    def test_a_number_goes_under_a_strong_name_only(self) -> None:
        cleaned, hit = _scrub(
            {"password": 987654321012, "pin": 1234, "sig_figs": 3, "pass_rate": 0.8,
             "auth": True, "count": 5}
        )
        assert cleaned == {"password": None, "pin": 1234, "sig_figs": 3, "pass_rate": 0.8,
                           "auth": True, "count": 5}
        assert hit

    def test_an_ordinary_value_under_a_weak_name_stays(self) -> None:
        values = {
            "signature": "Best regards, Support",
            "cert": "standard",
            "pass": "through",
            "webhook": "https://acme.example.test/callbacks/zendesk",
            "pin": "top",
            "session": "morning",
        }
        assert _scrub(values) == (values, False)

    def test_a_credential_under_a_weak_name_goes(self) -> None:
        cleaned, hit = _scrub({"signature": TOKEN, "pem": PEM, "webhook_url": SLACK_HOOK})
        assert cleaned == {
            "signature": "",
            "pem": "",
            "webhook_url": "https://hooks.slack.com/services/***",
        }
        assert hit

    def test_a_pair_is_named_by_its_entry_whatever_the_keys_are_called(self) -> None:
        cleaned, hit = _scrub(
            [
                {"header": "Authorization", "val": "hunter2"},
                {"name": "X-Trace", "value": "on"},
                {"param": "api_key", "v": "hunter2"},
            ]
        )
        assert cleaned == [
            {"header": "Authorization", "val": ""},
            {"name": "X-Trace", "value": "on"},
            {"param": "api_key", "v": ""},
        ]
        assert hit

    def test_the_allowed_values_of_a_secret_property_go(self) -> None:
        cleaned, _ = _scrub({"properties": {"token": {"enum": ["hunter2"], "examples": ["x1"]}}})
        assert cleaned == {"properties": {"token": {"enum": [""], "examples": [""]}}}

    def test_where_each_cut_was_is_recorded(self) -> None:
        found = _Found()
        _scrub({"a": [{"password": "x"}], "b": {"token": 5}, "c": "ok"}, found, "body")
        assert found.cut == ["body.a[0].password", "body.b.token"]


SHEET_ID = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"
HEX_ID = "a8aec43384f447ed84390e8e42c2e089"
UUID = "7c9e6679-7425-40de-944b-e07fc1b10ae6"
LOGO = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class TestShapes:
    @pytest.mark.parametrize(
        "text",
        [
            TOKEN,
            PEM,
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE",
            "Basic dXNlcjpwYXNz",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==",
            "Bearer abc123def456",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
            SLACK_HOOK,
            "https://discord.com/api/webhooks/123456789012345678/abcDEF123_token-value",
            "https://open.feishu.cn/open-apis/bot/v2/hook/0a1b2c3d-0000-4000-8000-0a1b2c3d4e5f",
            "https://svc:hunter2@db.example.test/x",
            "https://api.example.test/v1?api_key=hunter2",
            "https://storage.example.test/f?sig=abc&se=2026",
            "Server=db;Password=hunter2",
            "admin:hunter2@db.internal:5432",
        ],
    )
    def test_a_secret_by_its_shape(self, text: str) -> None:
        assert _secret_shaped(text)

    @pytest.mark.parametrize(
        "text",
        [
            "Looks a customer up by email and returns the open orders.",
            "Basic authentication is used by this endpoint",
            "src/components/Agents/AgentCard2/index",
            "api/v1/organizations/members/invitations",
            "-----BEGIN CERTIFICATE-----\nMIIC",
            "https://api.example.test/v1/hooks",
            "https://api.example.test/repos/acme/site/hooks/42",
            "https://api.example.test/v2/webhooks/subscriptions",
            "https://example.test/docs?page=2",
            f"https://sheets.example.test/v4/spreadsheets/{SHEET_ID}/values",
            "mailto:support@acme.example.test",
            AWS_SECRET,
            UUID,
            HEX_ID,
            SHEET_ID,
            LOGO,
            "x" * 5000,
        ],
    )
    def test_not_a_secret(self, text: str) -> None:
        assert not _secret_shaped(text)

    @pytest.mark.parametrize(
        "text", [AWS_SECRET, HEX_ID, SHEET_ID, "aB3dE5gH7jK9mN1pQ3sT5uV7wX9yZ1bC3d"]
    )
    def test_a_long_opaque_value_is_listed_for_review(self, text: str) -> None:
        assert _suspicious(text)

    @pytest.mark.parametrize(
        "text",
        [
            UUID,
            LOGO,
            "Summarise the ticket in two sentences.",
            "src/components/Agents/AgentCard2/index",
        ],
    )
    def test_not_listed_for_review(self, text: str) -> None:
        assert not _suspicious(text)

    def test_a_webhook_is_cut_after_what_names_it(self) -> None:
        assert _clean_text("target", SLACK_HOOK) == ("https://hooks.slack.com/services/***", True)

    def test_only_the_secret_parameter_leaves_a_url(self) -> None:
        url = "https://api.example.test/v1?page=2&api_key=hunter2&q={{input.q}}"
        assert _clean_text("url", url) == ("https://api.example.test/v1?page=2&q={{input.q}}", True)

    def test_an_id_in_a_path_stays(self) -> None:
        path = f"/sheets/{SHEET_ID}/values/{UUID}"
        assert _clean_text("path", path) == (path, False)

    def test_a_megabyte_of_letters_is_judged_at_once(self) -> None:
        # Unbounded, the URL pattern reads the rest of the text from every letter.
        for text in ("a" * 2_000_000, "a1" * 1_000_000, "word " * 400_000):
            _redact(text)
            _scrub({"body": text})


class TestProse:
    def test_only_the_secret_goes_from_a_description(self) -> None:
        text, hit = _redact(f"Calls the CRM. Test key: {TOKEN}, do not share.")
        assert text == f"Calls the CRM. Test key: {REMOVED}, do not share."
        assert hit

    def test_a_key_block_and_a_header_value_go(self) -> None:
        text, hit = _redact(f"Use header Authorization: Basic dXNlcjpwYXNz and this key\n{PEM}")
        assert text == f"Use header Authorization: Basic {REMOVED} and this key\n{REMOVED}"
        assert hit

    def test_a_url_keeps_its_address(self) -> None:
        text, hit = _redact("Docs at https://docs.example.test/a?api_key=hunter2pass.")
        assert text == "Docs at https://docs.example.test/a."
        assert hit

    def test_plain_text_is_untouched(self) -> None:
        for text in (
            "Summarise the ticket in two sentences. Ask {{input.name}} when unsure (max 3 times).",
            "Bearer authentication is required; Basic authentication is not accepted.",
            "See https://docs.example.test/guide?page=2 and src/lib/utils.ts.",
            "Escalate to mailto:oncall@acme.example.test when urgent.",
        ):
            assert _redact(text) == (text, False)

    def test_a_prompt_in_a_step_is_judged_by_its_content_not_its_key(self) -> None:
        cleaned, hit = _scrub(
            {
                "label": "Fetch token",
                "system_prompt": f"You hold {TOKEN} for the API.",
                "prompt_template": "Answer {{input.q}}",
                "password": "hunter2",
            }
        )
        assert cleaned == {
            "label": "Fetch token",
            "system_prompt": f"You hold {REMOVED} for the API.",
            "prompt_template": "Answer {{input.q}}",
            "password": "",
        }
        assert hit


class TestAuthConfig:
    FULL = {
        "token_prefix": "Bearer",
        "header_name": "X-Api-Key",
        "default_token": TOKEN,
        "default_username": "svc-account",
        "client_id": "client-id-123",
        "client_secret": "hunter2",
        "token_url": "https://idp.example.test/oauth/token?client_secret=hunter2",
        "authorization_url": "https://idp.example.test/oauth/authorize",
        "scopes": ["read", "write"],
        "passphrase": "hunter2",
        "extra": {"nested": {"password": "hunter2", "pin": 1234}},
        "password": 987654321012,
        "webhook_url": SLACK_HOOK,
    }

    @pytest.mark.parametrize(
        ("auth_type", "kept"),
        [
            ("none", {}),
            ("bearer", {"token_prefix": "Bearer"}),
            ("api_key", {"header_name": "X-Api-Key"}),
            ("basic", {}),
            (
                "oauth2",
                {
                    "token_url": "https://idp.example.test/oauth/token",
                    "authorization_url": "https://idp.example.test/oauth/authorize",
                    "scopes": ["read", "write"],
                },
            ),
            ("custom", {}),
        ],
    )
    def test_only_the_known_settings_of_the_type_travel(
        self, auth_type: str, kept: dict[str, Any]
    ) -> None:
        assert _carried_auth_config(auth_type, self.FULL) == (kept, True)

    def test_nothing_left_behind_is_said_when_nothing_was(self) -> None:
        assert _carried_auth_config("bearer", {"token_prefix": "Token"}) == (
            {"token_prefix": "Token"},
            False,
        )
        assert _carried_auth_config("none", None) == ({}, False)

    def test_a_setting_that_holds_a_secret_does_not_travel(self) -> None:
        assert _carried_auth_config("bearer", {"token_prefix": TOKEN}) == ({}, True)


class TestLaunch:
    def test_a_command_line_in_the_command_keeps_the_program(self) -> None:
        assert _clean_mcp_launch("/opt/tools/run --token=hunter2", None) == (
            "/opt/tools/run",
            None,
            ["command"],
        )
        assert _clean_mcp_launch("API_KEY=hunter2 npx", ["-y", "pkg"]) == (
            "npx",
            ["-y", "pkg"],
            ["command"],
        )

    def test_a_plain_command_and_arguments_stay(self) -> None:
        assert _clean_mcp_launch("npx", ["-y", "@scope/server", "--port", "8080"]) == (
            "npx",
            ["-y", "@scope/server", "--port", "8080"],
            [],
        )

    @pytest.mark.parametrize(
        "args",
        [
            ["--passphrase", "hunter2"],
            ["PASSPHRASE=hunter2"],
            ["--jwt=abc"],
            [AWS_SECRET],
            ["-H", "Authorization: Basic dXNlcjpwYXNz"],
        ],
    )
    def test_arguments_that_carry_a_secret_go_as_a_whole(self, args: list[str]) -> None:
        assert _clean_mcp_launch("npx", ["-y", "pkg", *args]) == ("npx", None, ["args"])


# ---------------------------------------------------------------------------
# Through the endpoints
# ---------------------------------------------------------------------------


def _blueprint(*steps: dict[str, Any]) -> dict[str, Any]:
    nodes = [
        {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {}},
        *steps,
        {"id": "end_1", "type": "end", "position": {"x": 9, "y": 0}, "data": {}},
    ]
    ids = [n["id"] for n in nodes]
    return {
        "schema_version": 2,
        "nodes": nodes,
        "edges": [
            {"id": f"{a}->{b}", "source": a, "target": b}
            for a, b in zip(ids, ids[1:], strict=False)
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }


class _Planted:
    """Secrets, each named after the field it is put in."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def token(self, where: str) -> str:
        tag = "".join(c for c in where.upper() if c.isalnum())
        return self.values.setdefault(where, f"sk-live-{tag}-0123456789abcdef0123")

    def word(self, where: str) -> str:
        """A short secret with no shape: recognised only by the name it sits under."""
        return self.values.setdefault(where, f"pw-{where}")

    def shaped(self, where: str, value: str) -> str:
        return self.values.setdefault(where, value)


# The author's own text: travels as written, and is listed for review.
AUTHOR_TEXT = ("agent.instructions", "skill.content", "skill.script")
AUTH_TYPES = ("bearer", "api_key", "basic", "oauth2", "none")
# A base64 key under a neutral name: not recognised, travels, listed for review.
UNRECOGNISED = tuple(f"{t}.body.aws" for t in AUTH_TYPES)


async def _planted_agent(world: World) -> tuple[Any, Agent, _Planted]:  # noqa: F811
    await world.enable_module("skills")
    await world.enable_module("workflows")
    olive = await world.user("olive")
    rex = await world.user("rex")
    p = _Planted()

    rows: list[Any] = []
    connector_ids: list[str] = []
    first_connector: Connector | None = None
    first_action: ConnectorAction | None = None
    for auth_type in ("bearer", "api_key", "basic", "oauth2", "none"):
        t = auth_type
        connector = Connector(
            id=_id(),
            user_id=olive.id,
            name=f"C-{t}",
            type="api",
            description="Billing API. Key " + p.token(f"{t}.description"),
            base_url=f"https://user:{p.word(t + '.base_url')}@api.example.test/v1",
            auth_type=t,
            auth_config={
                "token_prefix": "Bearer",
                "header_name": "X-Api-Key",
                "default_token": p.token(f"{t}.default_token"),
                "default_password": p.word(f"{t}.default_password"),
                "default_username": p.word(f"{t}.default_username"),
                "client_id": p.word(f"{t}.client_id"),
                "client_secret": p.word(f"{t}.client_secret"),
                "passphrase": p.word(f"{t}.passphrase"),
                "signature": p.word(f"{t}.signature"),
                "jwt": p.word(f"{t}.jwt"),
                "private_key": p.shaped(f"{t}.private_key", PEM.replace("MIIE", f"MIIE{t}")),
                "extra": {"nested": {"password": p.word(f"{t}.nested"), "pin": 73914682}},
                "password": 987654321012,
                "webhook_url": p.shaped(
                    f"{t}.webhook", SLACK_HOOK.replace("XXXX", t.upper()[:4].ljust(4, "Q"), 1)
                ),
                "token_url": "https://idp.example.test/token?client_secret="
                + p.word(f"{t}.token_url"),
                "headers": {"X-Tenant": p.word(f"{t}.header")},
                "wrapped": "{{a}} " + p.token(f"{t}.wrapped") + " {{b}}",
                "authorization": "{{a}} " + p.word(f"{t}.wrapped_named") + " {{b}}",
            },
        )
        action = ConnectorAction(
            id=_id(),
            connector_id=connector.id,
            name="act",
            description="Sends. Uses " + p.token(f"{t}.action.description"),
            method="POST",
            path=f"/x?api_key={p.word(t + '.action.path')}&page=2",
            parameters_schema={
                "type": "object",
                "properties": {
                    "token": {"type": "string", "default": p.word(f"{t}.schema.default")},
                    "note": {"type": "string", "description": "use " + p.token(f"{t}.schema.desc")},
                },
            },
            request_body_template={
                "auth": {"password": p.word(f"{t}.body.password"), "pin": 73914682},
                "hdrs": [{"header": "Authorization", "val": p.word(f"{t}.body.oddpair")}],
                "aws": p.shaped(f"{t}.body.aws", AWS_SECRET.replace("EXAMPLE", t.upper()[:3])),
                "pem": p.shaped(f"{t}.body.pem", PEM.replace("MIIE", f"MIIEbody{t}")),
                "basic": p.shaped(f"{t}.body.basic", f"Basic {t}dXNlcjpwYXNz1"),
            },
        )
        rows += [connector, action]
        connector_ids.append(connector.id)
        first_connector = first_connector or connector
        first_action = first_action or action
    assert first_connector is not None and first_action is not None

    servers = [
        MCPServer(
            id=_id(),
            user_id=olive.id,
            name="M-http",
            transport="streamable_http",
            description="Search. Token " + p.token("mcp.description"),
            url=f"https://mcp.example.test/mcp?k={p.word('mcp.url')}",
            env={"K": p.token("mcp.env")},
            headers={"Authorization": p.token("mcp.header"), p.token("mcp.header_name"): "x"},
            # A command line left on a server that is not started with one.
            command="run --token=" + p.word("mcp.http_command"),
            args=["--token=" + p.word("mcp.http_args")],
        ),
        MCPServer(
            id=_id(),
            user_id=olive.id,
            name="M-stdio",
            transport="stdio",
            command="/opt/tools/run --token=" + p.word("mcp.command"),
            args=["-y", "pkg", "--passphrase", p.word("mcp.args")],
            env={p.token("mcp.env_name"): "v"},
            working_dir="/home/olive/" + p.word("mcp.working_dir"),
        ),
    ]
    kb = KnowledgeBase(
        id=_id(), user_id=olive.id, name="KB", description="Docs. " + p.token("kb.description")
    )
    agent = Agent(
        id=_id(),
        user_id=olive.id,
        name="Helper",
        description="Helps. " + p.token("agent.description"),
        instructions="Use " + p.token("agent.instructions"),
        compact_instructions="Keep " + p.token("agent.compact_instructions"),
        suggested_prompts=["Try " + p.token("agent.suggested_prompts")],
        grounding_config={"api_key": p.word("agent.grounding"), "confidence_threshold": 0.5},
        connector_ids=connector_ids,
        mcp_server_ids=[s.id for s in servers],
        kb_ids=[kb.id],
        tool_categories=["web", "builder"],
        model_config_json={
            "skill_tool_mode": p.token("agent.mode"),
            "mcp_tool_mode": "legacy",
            "api_key": p.token("agent.model_key"),
        },
    )
    workflow = Workflow(
        id=_id(),
        user_id=olive.id,
        name="WF",
        description="Flow. " + p.token("wf.description"),
        blueprint=_blueprint(
            {
                "id": "c1",
                "type": "connector",
                "position": {"x": 1, "y": 0},
                "data": {
                    "connector_id": first_connector.id,
                    "action_id": first_action.id,
                    "label": "Call " + p.token("wf.label"),
                    "parameters": {
                        "url": "https://internal.example.test/api?sig=" + p.word("wf.url_sig"),
                        "password": 5550199321,
                    },
                },
            },
            {
                "id": "l1",
                "type": "llm",
                "position": {"x": 2, "y": 0},
                "data": {
                    "prompt_template": "Use key " + p.token("wf.prompt") + " to call",
                    "system_prompt": "System " + p.token("wf.system_prompt"),
                },
            },
        ),
        input_schema={"properties": {"pw": {"default": p.word("wf.input_default")}}},
        env_vars_blob=encrypt_credential({"REGION": p.token("wf.env")}),
    )
    theirs = Workflow(
        id=_id(),
        user_id=rex.id,
        name="Rex flow " + p.word("skill.ref_name"),
        blueprint=_blueprint(),
    )
    skill = Skill(
        id=_id(),
        user_id=olive.id,
        name="SK",
        description="Skill. " + p.token("skill.description"),
        content="Content " + p.token("skill.content"),
        script="print('" + p.token("skill.script") + "')",
        script_type="python",
        resource_refs=[
            {"type": "agent", "id": agent.id, "name": "Helper"},
            {"type": "workflow", "id": workflow.id, "name": "WF", "alias": "@wf"},
            # A workflow of Rex's that Olive cannot see: the skill kept its name.
            {
                "type": "workflow",
                "id": theirs.id,
                "name": theirs.name,
                "alias": "@" + p.word("skill.ref_alias"),
            },
        ],
    )
    await world.add(*rows, *servers, kb, agent, workflow, theirs, skill)
    return olive, agent, p


class TestAnExportWithASecretInEveryField:
    async def test_only_the_authors_own_text_keeps_one(self, world: World) -> None:  # noqa: F811
        olive, agent, planted = await _planted_agent(world)

        response = await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        text = response.text
        bundle = response.json()

        found = sorted(
            where
            for where, value in planted.values.items()
            if value in text or json.dumps(value)[1:-1] in text
        )
        assert found == sorted((*AUTHOR_TEXT, *UNRECOGNISED))
        # A number under a strong name is gone; under a weak one (pin) it stays.
        assert "987654321012" not in text and "5550199321" not in text
        assert "73914682" in text
        # The owner is told which texts to look at, and where the odd values are.
        assert bundle["review"] == [
            {"type": "agent", "name": "Helper", "field": "instructions"},
            {"type": "skill", "name": "SK", "field": "content"},
            {"type": "skill", "name": "SK", "field": "script"},
            *(
                {
                    "type": "connector",
                    "name": f"C-{t}",
                    "field": "actions[act].request_body_template.aws",
                }
                for t in AUTH_TYPES
            ),
        ]

    async def test_every_place_cut_is_listed_per_asset(self, world: World) -> None:  # noqa: F811
        olive, agent, _ = await _planted_agent(world)

        bundle = (
            await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        ).json()

        connector = next(c for c in bundle["connectors"] if c["name"] == "C-bearer")
        assert connector["cut"] == [
            "base_url",
            "actions[act].path",
            "actions[act].description",
            "actions[act].parameters_schema.properties.token.default",
            "actions[act].parameters_schema.properties.note.description",
            "actions[act].request_body_template.auth.password",
            "actions[act].request_body_template.hdrs[0].val",
            "actions[act].request_body_template.pem",
            "actions[act].request_body_template.basic",
            "description",
        ]
        workflow = bundle["workflows"][0]
        assert workflow["cut"] == [
            "blueprint.nodes[c1].data.label",
            "blueprint.nodes[c1].data.parameters.url",
            "blueprint.nodes[c1].data.parameters.password",
            "blueprint.nodes[l1].data.prompt_template",
            "blueprint.nodes[l1].data.system_prompt",
            "input_schema.properties.pw.default",
            "description",
        ]
        assert bundle["agent"]["cut"] == [
            "grounding_config.api_key",
            "description",
            "suggested_prompts[0]",
            "compact_instructions",
        ]

    async def test_what_is_kept_and_what_is_said_to_be_missing(self, world: World) -> None:  # noqa: F811
        olive, agent, _ = await _planted_agent(world)

        bundle = (
            await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        ).json()

        connectors = {c["name"]: c for c in bundle["connectors"]}
        assert connectors["C-bearer"]["auth_config"] == {"token_prefix": "Bearer"}
        assert connectors["C-api_key"]["auth_config"] == {"header_name": "X-Api-Key"}
        assert connectors["C-basic"]["auth_config"] is None
        assert connectors["C-oauth2"]["auth_config"] == {
            "token_url": "https://idp.example.test/token"
        }
        assert connectors["C-none"]["auth_config"] is None
        for connector in connectors.values():
            assert "credentials" in connector["needs_configuration"]
            assert connector["description"] == f"Billing API. Key {REMOVED}"
            assert connector["actions"][0]["description"] == f"Sends. Uses {REMOVED}"

        servers = {s["name"]: s for s in bundle["mcp_servers"]}
        assert servers["M-stdio"]["command"] == "/opt/tools/run"
        assert servers["M-stdio"]["args"] is None
        assert servers["M-stdio"]["env_keys"] == []
        assert set(servers["M-stdio"]["needs_configuration"]) == {
            "env",
            "command",
            "args",
            "working_dir",
        }
        assert (servers["M-http"]["command"], servers["M-http"]["args"]) == (None, None)
        assert servers["M-http"]["header_keys"] == ["Authorization"]

        assert bundle["agent"]["description"] == f"Helps. {REMOVED}"
        assert bundle["agent"]["suggested_prompts"] == [f"Try {REMOVED}"]
        assert bundle["agent"]["compact_instructions"] == f"Keep {REMOVED}"
        assert bundle["agent"]["grounding_config"] == {"api_key": "", "confidence_threshold": 0.5}
        assert "grounding" in bundle["agent"]["needs_configuration"]
        # A mode the runtime does not read and a builder category do not travel.
        assert bundle["agent"]["model_config_json"] == {"mcp_tool_mode": "legacy"}
        assert bundle["agent"]["tool_categories"] == ["web"]

        steps = {n["id"]: n["data"] for n in bundle["workflows"][0]["blueprint"]["nodes"]}
        assert steps["c1"]["label"] == f"Call {REMOVED}"
        assert steps["c1"]["parameters"] == {
            "url": "https://internal.example.test/api",
            "password": None,
        }
        assert steps["l1"] == {
            "prompt_template": f"Use key {REMOVED} to call",
            "system_prompt": f"System {REMOVED}",
        }

        # The reference to what the exporter cannot see: its type, nothing kept of it.
        assert bundle["skills"][0]["resource_refs"] == [
            {"type": "agent", "ref": "agent:1", "name": "Helper", "alias": None},
            {"type": "workflow", "ref": "workflow:1", "name": "WF", "alias": "@wf"},
            {"type": "workflow"},
        ]

    async def test_the_cut_list_reaches_the_importer(self, world: World) -> None:  # noqa: F811
        olive, agent, _ = await _planted_agent(world)
        gus = await world.user("gus")
        bundle = (
            await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        ).json()
        bundle["mcp_servers"] = [m for m in bundle["mcp_servers"] if m["transport"] != "stdio"]
        bundle["agent"]["mcp_server_refs"] = [m["ref"] for m in bundle["mcp_servers"]]

        result = (
            await world.call(
                "POST", "/api/asset-bundles/import", by=gus, content=json.dumps(bundle)
            )
        ).json()["data"]

        created = {(c["type"], c["name"]): c for c in result["created"]}
        exported = next(c for c in bundle["connectors"] if c["name"] == "C-bearer")
        assert created[("connector", "C-bearer")]["cut"] == exported["cut"]
        assert created[("agent", "Helper")]["cut"] == bundle["agent"]["cut"]


# ---------------------------------------------------------------------------
# A bundle with no secret in it goes out and comes back as it was
# ---------------------------------------------------------------------------

SHEET = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"
NOTION_DB = "a8aec43384f447ed84390e8e42c2e089"
GROUP = "7c9e6679-7425-40de-944b-e07fc1b10ae6"
IMAGE = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
# What differs on the importer's side by design: a connector starts as a
# draft, an MCP header's value is the importer's to fill in, and a server
# with a value to fill in starts switched off.
_BY_DESIGN = {
    ("connector", "Helpdesk", "status"),
    ("mcp", "Docs search", "headers"),
    ("mcp", "Docs search", "is_active"),
}
_NOT_COMPARED = {"id", "user_id", "created_at", "updated_at", "connector_id", "org_id"}


async def _ordinary_agent(world: World, owner: Any) -> Agent:  # noqa: F811
    connector = Connector(
        id=_id(),
        user_id=owner.id,
        name="Helpdesk",
        type="api",
        description="Ticketing API. Contact mailto:support@acme.example.test for access.",
        base_url="https://acme.zendesk.example.test/api/v2",
        auth_type="bearer",
        auth_config={"token_prefix": "Bearer"},
    )
    actions = [
        ConnectorAction(
            id=_id(),
            connector_id=connector.id,
            name="list_tickets",
            method="GET",
            description="List tickets in a view",
            path="/views/{{view_id}}/tickets.json?sort_by=created_at&page=1",
            parameters_schema={
                "type": "object",
                "properties": {
                    "view_id": {"type": "string", "description": "View id"},
                    "status": {"type": "string", "enum": ["open", "pending"], "default": "open"},
                    "signature": {"type": "string", "default": "Best regards, Support"},
                    "pin": {"type": "boolean", "default": False},
                    "sig_figs": {"type": "integer", "default": 3},
                    "pass_rate": {"type": "number", "default": 0.8},
                    "otp_length": {"type": "integer", "default": 6},
                },
                "required": ["view_id"],
            },
            response_extract="$.tickets",
        ),
        ConnectorAction(
            id=_id(),
            connector_id=connector.id,
            name="create_ticket",
            method="POST",
            path="/tickets.json",
            description="Create a ticket in the support group",
            request_body_template={
                "ticket": {
                    "subject": "{{subject}}",
                    "comment": {"body": "{{body}}"},
                    "group_id": GROUP,
                    "brand_logo": IMAGE,
                    "cert": "standard",
                    "pass": "through",
                    "webhook": "https://acme.example.test/callbacks/zendesk",
                    "tags": ["triage", "{{tag}}"],
                }
            },
            requires_confirmation=True,
        ),
        ConnectorAction(
            id=_id(),
            connector_id=connector.id,
            name="list_webhook_subscriptions",
            method="GET",
            path="/webhooks/subscriptions",
        ),
        ConnectorAction(
            id=_id(),
            connector_id=connector.id,
            name="append_row",
            method="POST",
            path=f"/sheets/{SHEET}/values/Sheet1!A1:append",
            request_body_template={"database_id": NOTION_DB, "values": [["{{ticket_id}}"]]},
        ),
    ]
    http = MCPServer(
        id=_id(),
        user_id=owner.id,
        name="Docs search",
        transport="streamable_http",
        url="https://93.184.216.34/mcp",
        headers={"Authorization": "x"},
    )
    clock = MCPServer(
        id=_id(),
        user_id=owner.id,
        name="Clock",
        transport="stdio",
        command="uvx",
        args=["mcp-server-time", "--local-timezone=Asia/Shanghai"],
    )
    kb = KnowledgeBase(
        id=_id(), user_id=owner.id, name="Support KB", chunk_size=800, chunk_overlap=100
    )
    workflow = Workflow(
        id=_id(),
        user_id=owner.id,
        name="Daily triage",
        description="Pull open tickets and summarise them",
        blueprint=_blueprint(
            {
                "id": "c1",
                "type": "connector",
                "position": {"x": 1, "y": 0},
                "data": {
                    "connector_id": connector.id,
                    "action_id": actions[0].id,
                    "label": "Open tickets",
                    "parameters": {"view_id": "{{inputs.view_id}}", "signature": "Thanks"},
                },
            },
            {
                "id": "c2",
                "type": "connector",
                "position": {"x": 2, "y": 0},
                "data": {
                    "connector_id": connector.id,
                    "action_id": actions[3].id,
                    "parameters": {"ticket_id": "{{c1.output}}", "spreadsheet_id": SHEET},
                },
            },
            {
                "id": "k1",
                "type": "knowledgeRetrieval",
                "position": {"x": 3, "y": 0},
                "data": {"kb_ids": [kb.id], "query_template": "policy for {{c1.output}}"},
            },
            {
                "id": "m1",
                "type": "mcp",
                "position": {"x": 4, "y": 0},
                "data": {"server_id": http.id, "tool_name": "search", "parameters": {}},
            },
            {
                "id": "l1",
                "type": "llm",
                "position": {"x": 5, "y": 0},
                "data": {
                    "prompt_template": "Summarise {{c1.output}}",
                    "system_prompt": "Escalate to mailto:oncall@acme.example.test when urgent.",
                },
            },
        ),
        input_schema={
            "type": "object",
            "properties": {
                "region": {"type": "string", "enum": ["us", "eu"], "default": "eu"},
                "batch_uuid": {"type": "string", "default": GROUP},
            },
        },
    )
    skill = Skill(
        id=_id(),
        user_id=owner.id,
        name="Escalation policy",
        content="Escalate P1 tickets within 15 minutes.",
        resource_refs=[
            {"type": "workflow", "id": workflow.id, "name": "Daily triage", "alias": "@triage"},
            {"type": "connector", "id": connector.id, "name": "Helpdesk", "alias": "@helpdesk"},
        ],
    )
    agent = Agent(
        id=_id(),
        user_id=owner.id,
        name="Support triage",
        description="Triage incoming tickets",
        instructions="Be concise.",
        suggested_prompts=["Show open tickets"],
        connector_ids=[connector.id],
        mcp_server_ids=[http.id, clock.id],
        kb_ids=[kb.id],
        skill_ids=[skill.id],
        tool_categories=["web", "knowledge"],
        model_config_json={"mcp_tool_mode": "legacy"},
        grounding_config={"enabled": True, "confidence_threshold": 0.6},
    )
    await world.add(connector, *actions, http, clock, kb, workflow, skill, agent)
    return agent


async def _assets(world: World, user: Any) -> dict[tuple[str, str], dict[str, Any]]:  # noqa: F811
    """Every asset of *user* by kind and name, ids replaced by the names they point at."""
    names: dict[str, str] = {}
    rows: dict[tuple[str, str], Any] = {}
    async with world.factory() as db:
        for kind, model in (
            ("agent", Agent),
            ("connector", Connector),
            ("mcp", MCPServer),
            ("kb", KnowledgeBase),
            ("workflow", Workflow),
            ("skill", Skill),
        ):
            for row in (await db.execute(select(model).where(model.user_id == user.id))).scalars():
                rows[(kind, row.name)] = row
                names[row.id] = f"<{kind} {row.name}>"
        connector_ids = [r.id for (k, _), r in rows.items() if k == "connector"]
        actions = (
            await db.execute(
                select(ConnectorAction).where(ConnectorAction.connector_id.in_(connector_ids))
            )
        ).scalars()
        for action in actions:
            rows[("action", action.name)] = action
            names[action.id] = f"<action {action.name}>"
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, row in rows.items():
        text = json.dumps(
            {
                c.key: getattr(row, c.key)
                for c in row.__mapper__.column_attrs
                if c.key not in _NOT_COMPARED
            },
            default=str,
            sort_keys=True,
        )
        for rid, name in names.items():
            text = text.replace(rid, name)
        out[key] = json.loads(text)
    return out


class TestABundleWithNoSecretGoesOutAndComesBack:
    async def test_every_field_comes_back_as_it_was(self, world: World) -> None:  # noqa: F811
        await world.enable_module("skills")
        await world.enable_module("workflows")
        olive = await world.user("olive")
        gus = await world.user("gus", admin=True)
        agent = await _ordinary_agent(world, olive)

        bundle = (
            await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        ).json()
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("ALLOW_STDIO_MCP", "true")
            result = (
                await world.call(
                    "POST", "/api/asset-bundles/import", by=gus, content=json.dumps(bundle)
                )
            ).json()["data"]

        before = await _assets(world, olive)
        after = await _assets(world, gus)
        assert set(after) == set(before)
        changed = {
            (kind, name, column)
            for (kind, name), row in before.items()
            for column in row
            if row[column] != after[(kind, name)][column]
        }
        assert changed == _BY_DESIGN
        # Nothing was cut; the opaque ids that stayed are listed for review.
        kinds = ("connectors", "workflows", "mcp_servers")
        assert all(not part["cut"] for kind in kinds for part in bundle[kind])
        assert not bundle["agent"]["cut"]
        assert bundle["review"] == [
            {"type": "workflow", "name": "Daily triage",
             "field": "blueprint.nodes[c2].data.parameters.spreadsheet_id"},
            {"type": "connector", "name": "Helpdesk", "field": "actions[append_row].path"},
            {"type": "connector", "name": "Helpdesk",
             "field": "actions[append_row].request_body_template.database_id"},
        ]
        # The step that names the imported server is told it is switched off.
        assert result["warnings"] == [
            {
                "code": "workflow_reference_not_enabled",
                "args": {"workflow": "Daily triage", "node": "m1", "type": "mcp_server"},
            }
        ]

        # Exported again from the importer's side, the file is the same.
        again = (
            await world.call("GET", f"/api/agents/{result['agent_id']}/export-bundle", by=gus)
        ).json()
        for key in ("agent", "skills", "workflows", "connectors", "mcp_servers",
                    "knowledge_bases", "review"):
            assert again[key] == bundle[key], key

    async def test_without_stdio_rights_the_same_file_is_refused(self, world: World) -> None:  # noqa: F811
        olive = await world.user("olive")
        pat = await world.user("pat")
        agent = await _ordinary_agent(world, olive)
        bundle = (
            await world.call("GET", f"/api/agents/{agent.id}/export-bundle", by=olive)
        ).json()
        before = await _assets(world, pat)

        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("ALLOW_STDIO_MCP", "true")
            refused = await world.call(
                "POST", "/api/asset-bundles/import", by=pat, content=json.dumps(bundle),
                expect=403,
            )

        assert refused.json()["error_code"] == "stdio_mcp_admin_only"
        assert await _assets(world, pat) == before == {}


class TestAnIdOfTheSourceInstance:
    async def test_goes_and_an_outside_id_stays(self, world: World) -> None:  # noqa: F811
        await world.enable_module("workflows")
        olive = await world.user("olive")
        rex = await world.user("rex")
        theirs = Connector(id=_id(), user_id=rex.id, name="Rex", type="api")
        flow = Workflow(
            id=_id(),
            user_id=olive.id,
            name="F",
            blueprint=_blueprint(
                {
                    "id": "l1",
                    "type": "llm",
                    "position": {"x": 1, "y": 0},
                    "data": {
                        "prompt_template": f"Ask about {theirs.id.upper()}",
                        "parameters": {"owner": olive.id, "external": GROUP},
                    },
                }
            ),
        )
        agent = Agent(id=_id(), user_id=olive.id, name="A")
        await world.add(theirs, flow, agent)

        bundle = (
            await world.call(
                "GET",
                f"/api/agents/{agent.id}/export-bundle",
                by=olive,
                params={"workflow_ids": [flow.id]},
            )
        ).json()

        step = bundle["workflows"][0]["blueprint"]["nodes"][1]["data"]
        assert step["parameters"] == {"owner": "", "external": GROUP}
        assert step["prompt_template"] == f"Ask about {REMOVED}"
        assert bundle["workflows"][0]["cut"] == [
            "blueprint.nodes[l1].data.prompt_template",
            "blueprint.nodes[l1].data.parameters.owner",
        ]


class TestAStdioCommandLineIsCheckedAsWritten:
    @pytest.mark.parametrize(
        "command",
        [
            f"npx --token={TOKEN}",
            f"LD_PRELOAD=/tmp/x.so API_KEY={TOKEN} npx",
            f"evil/npx --token={TOKEN}",
            f"/tmp/evil/npx --api-key {TOKEN}",
        ],
    )
    async def test_a_command_the_create_endpoint_refuses_is_refused(
        self, world: World, command: str  # noqa: F811
    ) -> None:
        root = await world.user("root", admin=True)
        bundle = {
            "format": "fim_asset_bundle",
            "version": 1,
            "agent": {"name": "A"},
            "mcp_servers": [{"ref": "m1", "name": "S", "transport": "stdio", "command": command}],
        }
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("ALLOW_STDIO_MCP", "true")
            created = await world.call(
                "POST", "/api/mcp-servers", by=root,
                json={"name": "S", "transport": "stdio", "command": command}, expect=400,
            )
            refused = await world.call(
                "POST", "/api/asset-bundles/import", by=root, content=json.dumps(bundle),
                expect=400,
            )

        assert created.json()["error_code"] == refused.json()["error_code"]
        assert refused.json()["error_code"] == "stdio_command_not_allowed"
        async with world.factory() as db:
            assert (await db.execute(select(MCPServer))).scalars().all() == []


class TestAnAgentTooLargeForOneFile:
    async def test_the_export_names_what_does_not_fit(self, world: World) -> None:  # noqa: F811
        from fim_one.web.services.asset_bundle import MAX_ACTIONS_PER_CONNECTOR

        olive = await world.user("olive")
        connector = Connector(id=_id(), user_id=olive.id, name="Big API", type="api")
        actions = [
            ConnectorAction(connector_id=connector.id, name=f"op{i}", method="GET", path=f"/{i}")
            for i in range(MAX_ACTIONS_PER_CONNECTOR + 1)
        ]
        agent = Agent(id=_id(), user_id=olive.id, name="A", connector_ids=[connector.id])
        await world.add(connector, *actions, agent)

        refused = await world.call(
            "GET", f"/api/agents/{agent.id}/export-bundle", by=olive, expect=422
        )

        body = refused.json()
        assert body["error_code"] == "bundle_export_too_large"
        assert body["error_args"] == {
            "part": "actions",
            "name": "Big API",
            "count": str(MAX_ACTIONS_PER_CONNECTOR + 1),
            "limit": str(MAX_ACTIONS_PER_CONNECTOR),
        }
        assert "imported" not in body["detail"]

    async def test_too_many_of_one_kind(self, world: World) -> None:  # noqa: F811
        olive = await world.user("olive")
        kbs = [KnowledgeBase(id=_id(), user_id=olive.id, name=f"K{i}") for i in range(51)]
        agent = Agent(id=_id(), user_id=olive.id, name="A", kb_ids=[k.id for k in kbs])
        await world.add(*kbs, agent)

        refused = await world.call(
            "GET", f"/api/agents/{agent.id}/export-bundle", by=olive, expect=422
        )

        assert refused.json()["error_args"]["part"] == "knowledge_bases"


class TestAnImportWithSecretsWrittenIn:
    async def test_none_is_stored(self, world: World) -> None:  # noqa: F811
        gus = await world.user("gus")
        hand_written = {
            "format": "fim_asset_bundle",
            "version": 1,
            "agent": {
                "name": "A",
                "description": f"Agent {TOKEN}",
                "compact_instructions": f"Keep {TOKEN}",
                "suggested_prompts": [f"Try {TOKEN}"],
                "grounding_config": {"api_key": "hunter2pass", "pin": 4821},
                "connector_refs": ["c1"],
                "mcp_server_refs": ["m1"],
            },
            "connectors": [
                {
                    "ref": "c1",
                    "name": "C",
                    "connector_type": "api",
                    "description": f"Connector {TOKEN}",
                    "base_url": SLACK_HOOK,
                    "auth_type": "bearer",
                    "auth_config": {
                        "token_prefix": "Bearer",
                        "default_username": "svc",
                        "passphrase": "hunter2pass",
                        "password": 987654321012,
                    },
                    "actions": [
                        {
                            "name": "act",
                            "path": "/x",
                            "description": f"Action {TOKEN}",
                            "request_body_template": {
                                "hdrs": [{"header": "Authorization", "val": "hunter2pass"}],
                                "pem": PEM,
                                "aws": AWS_SECRET,
                            },
                        }
                    ],
                }
            ],
            "mcp_servers": [
                {
                    "ref": "m1",
                    "name": "M",
                    "transport": "sse",
                    "url": "https://93.184.216.34/sse",
                    "description": f"Server {TOKEN}",
                    "env_keys": ["REGION", TOKEN],
                    "header_keys": ["Authorization"],
                }
            ],
        }

        await world.call(
            "POST", "/api/asset-bundles/import", by=gus, content=json.dumps(hand_written)
        )

        async with world.factory() as db:
            stored: list[str] = []
            for model in (Agent, Connector, ConnectorAction, MCPServer):
                for row in (await db.execute(select(model))).scalars():
                    stored.append(
                        json.dumps(
                            {c.key: getattr(row, c.key) for c in row.__mapper__.column_attrs},
                            default=str,
                        )
                    )
        text = "\n".join(stored)
        for secret in (TOKEN, "hunter2pass", "987654321012", "MIIEvQIBADANBg"):
            assert secret not in text
        # A number under a weak name and an unrecognised base64 key are kept.
        assert '"pin": 4821' in text and AWS_SECRET in text
        assert "XXXXXXXXXXXXXXXXXXXXXXXX" not in text
        assert '"svc"' not in text
        assert f"Agent {REMOVED}" in text and f"Action {REMOVED}" in text
