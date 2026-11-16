"""An agent and what it uses, as one portable file.

:func:`export_agent_bundle` writes an agent together with the skills,
workflows, connectors, MCP servers and knowledge-base definitions it
references into one JSON document; :func:`import_bundle` creates them
again for another user, in another organization or on another instance.

What a bundle never holds:

- a credential. A connector's stored credential and database connection,
  an MCP server's env and header *values*, a workflow's env var *values*
  and an agent's model endpoint and key stay behind. Of a connector's
  ``auth_config`` only the settings listed per ``auth_type`` travel
  (:data:`_AUTH_CONFIG_KEYS`); a key that list does not know stays behind
  whatever it holds. The names that need a value travel, so the importer
  is told what to configure, and what was left out is listed per asset
  under ``needs_configuration``.
- anything that is not the exporter's own. A referenced asset somebody
  else owns is listed under ``omitted`` (by name when the exporter can see
  it, by type alone when not) and its definition is not written.
- a knowledge base's documents, a workflow's runs, keys and schedule, or
  an id of the instance it came from: assets name each other by a
  reference local to the file, and a workflow step that named something
  that does not travel (or a person, as a Human Intervention assignee) is
  left empty and listed.

How a secret is recognised in the free-form parts (a step's parameters, an
action's schema and body, ``grounding_config``, a launch command): by the
name of the field and by the shape of the value (:func:`_names_secret`,
:func:`_secret_shaped`). A string or a number under a secret's name is
emptied; a string shaped like a credential is emptied; in a description,
a label or a prompt only the recognised part is replaced by
:data:`REMOVED`. A short secret with no shape under a neutral name
(``"note": "hunter2"``, a bare word among launch arguments) is not
recognised and travels.

What travels as written: an agent's instructions and a skill's content
and script. They are the author's text and are not changed; the export
lists under ``review`` which of them hold something shaped like a secret,
so the owner can look before sharing the file.

What an import does: every asset is checked by the rule its own create
endpoint applies (the workflow blueprint schema, the stdio rule for MCP
servers, the address checks), is created as the importer's own, private
and unpublished, and never replaces an existing one: a name the importer
already uses gets ``(imported)`` appended. The cleaning an export does is
done again on the way in, so a secret written into the file by hand is
not stored. A bundle that fails a check creates nothing.

Skills and workflows are modules an administrator can switch off. While
one is off its assets are not written into an export, and a bundle that
holds any is refused (``bundle_module_disabled``): the module's own
endpoints do not exist then either.
"""

from __future__ import annotations

import asyncio
import copy
import re
import shlex
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.assembly.mcp_address import (
    URL_FRAGMENT,
    URL_QUERY,
    launch_args_carry_secret,
    names_a_secret,
    strip_path_secrets,
    strip_url_secrets,
    url_carries_secret,
    url_secret_reasons,
    value_is_secret_shaped,
)
from fim_one.core.assembly.visibility import resolve_visibility
from fim_one.core.audit import actions
from fim_one.web.audit_events import record_resource
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.skill import Skill
from fim_one.db.models.user import User
from fim_one.db.models.workflow import Workflow
from fim_one.web.exceptions import AppError
from fim_one.web.schemas.agent import AgentCreate
from fim_one.web.schemas.connector import ConnectorImportRequest
from fim_one.web.schemas.knowledge_base import KBCreate
from fim_one.web.schemas.mcp_server import MCPServerCreate
from fim_one.web.schemas.skill import SkillCreate
from fim_one.web.services.feature_flags import (
    SETTING_FEATURE_SKILLS,
    SETTING_FEATURE_WORKFLOWS,
    is_feature_enabled,
)

__all__ = [
    "BUNDLE_FORMAT",
    "BUNDLE_VERSION",
    "MAX_ACTIONS",
    "MAX_ACTIONS_PER_CONNECTOR",
    "MAX_ASSETS",
    "MAX_BUNDLE_BYTES",
    "MAX_ITEMS",
    "REMOVED",
    "ImportedAsset",
    "ImportResult",
    "ImportWarning",
    "export_agent_bundle",
    "import_bundle",
]

BUNDLE_FORMAT = "fim_asset_bundle"
BUNDLE_VERSION = 1
# The size of the file an import accepts, and how many assets of each kind.
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_ITEMS: dict[str, int] = {
    "skills": 50,
    "workflows": 20,
    "connectors": 50,
    "mcp_servers": 50,
    "knowledge_bases": 50,
}
MAX_ACTIONS_PER_CONNECTOR = 100
# The whole file: the agent and everything it carries, and the actions of
# all its connectors together. One import writes at most this many rows.
MAX_ASSETS = 100
MAX_ACTIONS = 1000
MAX_OMITTED = 500

# The keys of an agent's model settings that travel: how tools are offered,
# nothing that names a model, an endpoint, a key or a channel of the source.
# Each takes one of the values the runtime reads; anything else is not a mode.
_AGENT_MODES: dict[str, tuple[str, ...]] = {
    "skill_tool_mode": ("progressive", "inline"),
    "mcp_tool_mode": ("progressive", "legacy"),
    "connector_tool_mode": ("progressive", "legacy"),
    "database_tool_mode": ("progressive", "legacy"),
}
_AGENT_MODEL_KEYS = tuple(_AGENT_MODES)
# The tool categories an agent may be limited to: those of the built-in
# tools. The builder categories (``builder``, ``agent_builder``,
# ``db_builder``) switch on tools that edit other assets and belong to the
# platform's own builder agents; they do not travel either way.
_TOOL_CATEGORIES = frozenset(
    {
        "general",
        "web",
        "computation",
        "filesystem",
        "knowledge",
        "mcp",
        "connector",
        "database",
        "files",
        "document",
        "media",
        "interaction",
        "skills",
        "system",
        "workflows",
    }
)

_KINDS: dict[str, Any] = {
    "skill": Skill,
    "workflow": Workflow,
    "connector": Connector,
    "mcp_server": MCPServer,
    "knowledge_base": KnowledgeBase,
}


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------

_Ref = Field(min_length=1, max_length=64)
_Name = Field(min_length=1, max_length=200)


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore")


class BundleSkillRef(_Part):
    """A resource a skill names: by ``ref`` when it is in the file, by name alone when not."""

    type: str = Field(max_length=30)
    ref: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    alias: str | None = Field(default=None, max_length=200)


class BundleSkill(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    content: str = ""
    script: str | None = None
    script_type: Literal["python", "shell"] | None = None
    resource_refs: list[BundleSkillRef] = Field(default_factory=list, max_length=200)


class BundleWorkflow(_Part):
    ref: str = _Ref
    name: str = _Name
    icon: str | None = Field(default=None, max_length=100)
    description: str | None = None
    blueprint: dict[str, Any]
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    # Names of the env vars the workflow reads; their values stay behind.
    env_keys: list[str] = Field(default_factory=list, max_length=200)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleAction(_Part):
    # What a workflow step of the file calls the action by.
    ref: str | None = Field(default=None, max_length=64)
    name: str = _Name
    description: str | None = None
    method: str = Field(default="GET", max_length=10)
    path: str = Field(max_length=500)
    parameters_schema: dict[str, Any] | None = None
    request_body_template: dict[str, Any] | None = None
    response_extract: str | None = Field(default=None, max_length=200)
    requires_confirmation: bool = False


class BundleConnector(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    icon: str | None = Field(default=None, max_length=100)
    connector_type: str = Field(pattern=r"^(api|database)$")
    base_url: str | None = Field(default=None, max_length=500)
    auth_type: str = Field(default="none", max_length=20)
    auth_config: dict[str, Any] | None = None
    actions: list[BundleAction] = Field(default_factory=list, max_length=MAX_ACTIONS_PER_CONNECTOR)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleMCPServer(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    transport: Literal["stdio", "sse", "streamable_http"]
    command: str | None = Field(default=None, max_length=500)
    args: list[str] | None = Field(default=None, max_length=100)
    url: str | None = Field(default=None, max_length=500)
    # Names only: the values are the importer's to supply.
    env_keys: list[str] = Field(default_factory=list, max_length=100)
    header_keys: list[str] = Field(default_factory=list, max_length=100)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleKnowledgeBase(_Part):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    chunk_strategy: str = Field(default="recursive", max_length=20)
    chunk_size: int = 1000
    chunk_overlap: int = 200
    retrieval_mode: str = Field(default="hybrid", max_length=20)


class BundleAgent(_Part):
    ref: str = Field(default="agent:1", min_length=1, max_length=64)
    name: str = _Name
    icon: str | None = Field(default=None, max_length=100)
    description: str | None = None
    instructions: str | None = None
    execution_mode: str = Field(default="react", max_length=20)
    model_config_json: dict[str, Any] | None = None
    tool_categories: list[str] | None = Field(default=None, max_length=100)
    suggested_prompts: list[str] | None = Field(default=None, max_length=50)
    compact_instructions: str | None = None
    grounding_config: dict[str, Any] | None = None
    confirmation_mode: str = Field(default="auto", max_length=20)
    confirmation_approver_scope: str = Field(default="initiator", max_length=20)
    require_confirmation_for_all: bool = False
    suggest_followups: bool = False
    skill_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["skills"])
    connector_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["connectors"])
    mcp_server_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["mcp_servers"])
    kb_refs: list[str] = Field(default_factory=list, max_length=MAX_ITEMS["knowledge_bases"])
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleOmitted(_Part):
    type: str = Field(max_length=30)
    name: str | None = Field(default=None, max_length=200)


class BundleFile(_Part):
    format: str
    version: int
    exported_at: str | None = Field(default=None, max_length=64)
    agent: BundleAgent
    skills: list[BundleSkill] = Field(default_factory=list, max_length=MAX_ITEMS["skills"])
    workflows: list[BundleWorkflow] = Field(default_factory=list, max_length=MAX_ITEMS["workflows"])
    connectors: list[BundleConnector] = Field(
        default_factory=list, max_length=MAX_ITEMS["connectors"]
    )
    mcp_servers: list[BundleMCPServer] = Field(
        default_factory=list, max_length=MAX_ITEMS["mcp_servers"]
    )
    knowledge_bases: list[BundleKnowledgeBase] = Field(
        default_factory=list, max_length=MAX_ITEMS["knowledge_bases"]
    )
    omitted: list[BundleOmitted] = Field(default_factory=list, max_length=MAX_OMITTED)


# ---------------------------------------------------------------------------
# Keeping secrets out
# ---------------------------------------------------------------------------

# What a recognised secret inside a description or a prompt is replaced by.
REMOVED = "[removed]"

# Field names read as secrets here on top of the address rule's vocabulary
# (:data:`fim_one.core.assembly.mcp_address.SECRET_NAME_WORDS`). The wider
# list is this module's alone: a false positive here empties a field of an
# exported file, there it would stop a shared MCP server from connecting.
_EXTRA_SECRET_WORDS = (
    "passphrase",
    "signature",
    "sig",
    "jwt",
    "pass",
    "pw",
    "sessionid",
    "pem",
    "cert",
    "certificate",
    "hmac",
    "otp",
    "pin",
    "webhook",
)
# Names that end in a word that elsewhere only says where a secret is
# (``…_url``), and whose value is one all the same.
_SECRET_WHOLE_NAMES = frozenset(
    {
        "webhookurl",
        "webhookuri",
        "databaseurl",
        "databaseuri",
        "dburl",
        "dburi",
        "redisurl",
        "mongourl",
        "mongouri",
        "mongodburi",
        "connectionurl",
        "connectionuri",
    }
)

# The keys a list of name/value pairs (headers, form fields, variables) names
# an entry by, and the keys that hold what the entry or a schema property is set to.
_PAIR_NAME_KEYS = ("key", "name", "header", "field", "param", "parameter")
_VALUE_KEYS = (
    "value",
    "val",
    "v",
    "default",
    "default_value",
    "example",
    "examples",
    "const",
    "enum",
)
# Keys whose value is text written for a reader: a description, a label, a
# prompt. Judged by what is in it, never emptied for what it is called, and
# a secret found in it is replaced where it stands.
_PROSE_KEYS = frozenset(
    {
        "description",
        "label",
        "title",
        "prompt",
        "prompt_template",
        "system_prompt",
        "user_prompt",
        "llm_prompt",
        "prompt_message",
        "query_template",
    }
)
# One ``{{variable}}``, and nothing that could hold a literal between two.
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
# A scheme is at most 32 characters: unbounded, a megabyte of letters with
# no ``://`` in it is scanned once from every one of them.
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^\s\"'<>]+")
_URL_TRAILING = ".,;:!?)]}>'\"`"
# What stands around a token in a sentence without being part of it.
_WRAPPING = "'\"`()[]{}<>,;"

# A PEM private key, to its END line or to the end of the text.
_PEM_PRIVATE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|.*)",
    re.DOTALL,
)
# ``Basic <base64>`` / ``Bearer <token>`` inside a sentence. The word after
# the scheme counts when it is not a word: see :data:`_NOT_A_WORD`.
_SCHEME_CREDENTIAL = re.compile(
    r"(?i)(?<![A-Za-z0-9_\-])(?:basic|bearer)\s+([A-Za-z0-9._~+/\-]{8,}={0,2})"
)
_NOT_A_WORD = re.compile(r"[a-z][A-Z]|[0-9]|[+/=]")
# A run of the base64 alphabet long enough to be a key (an AWS secret access
# key is forty of them), with ``/`` or ``+`` in it.
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/_\-.])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/_\-])")
_WORD_LIKE = re.compile(r"[A-Z]?[a-z]+(?:[A-Z][a-z]+)*[0-9]*|[0-9]+")
# Path words after which the rest of a URL is the secret of a webhook.
_WEBHOOK_SEGMENTS = frozenset({"webhook", "webhooks", "hook", "hooks"})
_WEBHOOK_TOKEN = re.compile(r"[A-Za-z0-9_\-]{12,}")
# An unbroken piece of text longer than this is data, not a word, and is
# treated as a secret without being looked into.
_LONGEST_WORD = 4096


def _plain(text: str, filler: str = "v") -> str:
    """*text* with every ``{{variable}}`` reduced to *filler*: what is literally written."""
    return _TEMPLATE.sub(filler, text)


def _names_secret(name: str) -> bool:
    """Whether a field called *name* holds a secret, by this module's wider vocabulary."""
    if names_a_secret(name, _EXTRA_SECRET_WORDS):
        return True
    return re.sub(r"[^a-z0-9]", "", name.lower()) in _SECRET_WHOLE_NAMES


def _is_base64_secret(text: str) -> bool:
    """Whether *text* holds a base64 run that reads as a key and not as a path.

    Thirty-two or more characters of ``[A-Za-z0-9+/]`` with a ``/`` or a
    ``+``, an upper-case letter, a lower-case letter and a digit, in which
    fewer than half of the pieces between ``/`` and ``+`` are plain words
    (``src``, ``AgentCard2``, ``2024``). A long path of odd directory
    names and a base64 payload (an inline image) are taken for keys too.
    """
    for match in _BASE64_RUN.finditer(text):
        run = match.group(0).rstrip("=")
        if not re.search(r"[/+]", run):
            continue
        if not (re.search(r"[A-Z]", run) and re.search(r"[a-z]", run) and re.search(r"[0-9]", run)):
            continue
        pieces = [piece for piece in re.split(r"[/+]", run) if piece]
        words = sum(1 for piece in pieces if _WORD_LIKE.fullmatch(piece))
        if words * 2 < len(pieces):
            return True
    return False


def _secret_shaped(text: str | None) -> bool:
    """Whether *text* is a credential by its shape.

    What the address rule recognises (:func:`value_is_secret_shaped`: a
    known token prefix, a long opaque value, a UUID, a connection string, a
    URL with a credential), and also a PEM private key, ``Basic <base64>``
    / ``Bearer <token>`` anywhere in the text, and a base64 key
    (:func:`_is_base64_secret`).
    """
    if not text:
        return False
    if len(text) > _LONGEST_WORD and not re.search(r"\s", text):
        return True
    if "://" in text:
        # A URL is judged by this module's rule (a plain query string is
        # not a secret), the text around it by its shape.
        if any(
            _url_has_secret(m.group(0).rstrip(_URL_TRAILING)) for m in _URL_IN_TEXT.finditer(text)
        ):
            return True
        text = _URL_IN_TEXT.sub(" ", text)
    if value_is_secret_shaped(text) or _PEM_PRIVATE.search(text) or _is_base64_secret(text):
        return True
    return any(_NOT_A_WORD.search(m.group(1)) for m in _SCHEME_CREDENTIAL.finditer(text))


def _webhook_cut(url: str) -> str | None:
    """*url* without the part of its path that is a webhook's secret, or ``None``.

    A webhook address authenticates by its path
    (``https://hooks.slack.com/services/T…/B…/…``,
    ``…/api/webhooks/<id>/<token>``, ``…/bot/v2/hook/<token>``). On a host
    named ``hooks.…`` everything after the first path segment goes; on any
    host, what follows a ``webhook(s)`` / ``hook(s)`` segment goes when it
    ends in twelve or more token characters.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return None
    segments = parts.path.split("/")
    marker: int | None = None
    if host.startswith("hooks.") and len(segments) > 2 and any(segments[2:]):
        marker = 1
    else:
        for index, segment in enumerate(segments):
            if segment.lower() in _WEBHOOK_SEGMENTS:
                last = next((s for s in reversed(segments[index + 1 :]) if s), "")
                if _WEBHOOK_TOKEN.fullmatch(last):
                    marker = index
                break
    if marker is None:
        return None
    return f"{parts.scheme}://{host}{port}{'/'.join(segments[: marker + 1])}/***"


def _url_has_secret(url: str) -> bool:
    """Whether *url* carries a credential.

    The address rule (:func:`url_secret_reasons`) takes any query string
    for one, which is right for an MCP address and would cut every
    ``?page=2`` out of a connector. Here a query string counts when one of
    its parameters is named after a secret or holds a value shaped like
    one. A webhook address (:func:`_webhook_cut`) carries one in its path.
    """
    reasons = set(url_secret_reasons(url))
    if reasons - {URL_QUERY, URL_FRAGMENT}:
        return True
    if _webhook_cut(url) is not None:
        return True
    parts = urlsplit(url)
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if value and not _TEMPLATE.fullmatch(value.strip()) and _names_secret(name):
            return True
        if _secret_shaped(_plain(value)):
            return True
    return _secret_shaped(_plain(parts.fragment))


def _bare_url(url: str) -> str:
    """*url* (literal, variables reduced) cut back to its address."""
    return _webhook_cut(url) or strip_url_secrets(url) or ""


def _cut_urls(text: str) -> tuple[str, bool]:
    """*text* with every URL that carries a credential cut back to its address."""
    changed = False
    if "://" not in text:
        return text, False

    def bare(match: re.Match[str]) -> str:
        nonlocal changed
        url = match.group(0)
        # Judged and cut as literally written: a variable in the part that
        # goes would leave its braces behind. Closing punctuation after
        # the URL belongs to the sentence.
        literal = _plain(url)
        core = literal.rstrip(_URL_TRAILING)
        if not _url_has_secret(core):
            return url
        changed = True
        return _bare_url(core) + literal[len(core) :]

    return _URL_IN_TEXT.sub(bare, text), changed


def _redact_tokens(text: str) -> tuple[str, bool]:
    """*text* with what is shaped like a credential, URLs aside, replaced by :data:`REMOVED`.

    A PEM private key and the value after ``Basic`` / ``Bearer`` go as a
    span; the rest is judged one white-space-separated piece at a time
    (:func:`_secret_shaped`), so ``key=sk-…`` goes with its name. A
    ``{{variable}}`` is not a literal and stays when nothing next to it is
    one.
    """
    changed = False

    def whole(_match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        return REMOVED

    def scheme(match: re.Match[str]) -> str:
        nonlocal changed
        if not _NOT_A_WORD.search(match.group(1)):
            return match.group(0)
        changed = True
        return match.group(0)[: match.start(1) - match.start(0)] + REMOVED

    text = _SCHEME_CREDENTIAL.sub(scheme, _PEM_PRIVATE.sub(whole, text))
    pieces = re.split(r"(\s+)", text)
    for index, piece in enumerate(pieces):
        core = piece.strip(_WRAPPING)
        if not core or "://" in core or core == REMOVED:
            continue
        # No shape of a credential is shorter than five characters, and a
        # short run of letters alone is a word.
        if len(core) < 5 or (len(core) < 20 and core.isalpha()):
            continue
        if any(_secret_shaped(literal) for literal in _plain(core, " ").split()):
            pieces[index] = piece.replace(core, REMOVED)
            changed = True
    return "".join(pieces), changed


def _redact(text: str | None) -> tuple[str | None, bool]:
    """A description or a prompt without the secrets in it; whether it held one.

    Only what is recognised goes (a credential in a URL is cut, a token is
    replaced by :data:`REMOVED`); the text around it stays.
    """
    if not text:
        return text, False
    cut, url_hit = _cut_urls(text)
    redacted, token_hit = _redact_tokens(cut)
    return redacted, url_hit or token_hit


def _holds_secret(text: str | None) -> bool:
    """Whether :func:`_redact` would change *text*: for text that travels as written."""
    return _redact(text)[1]


def _clean_text(key: str | None, text: str) -> tuple[str, bool]:
    """*text* without the secret it holds; whether it held one.

    A string that is one ``{{variable}}`` is a reference and stays; a
    literal written next to a variable is judged like any other. Text
    under a prose key (:data:`_PROSE_KEYS`) keeps everything but the
    secret (:func:`_redact`). Any other string is emptied when the key it
    sits under is named after a secret or when something in it is shaped
    like a token; a URL in it that carries a credential is cut back to its
    address and the rest of the text stays.
    """
    if not text or _TEMPLATE.fullmatch(text.strip()):
        return text, False
    if key is not None and key.lower() in _PROSE_KEYS:
        redacted, hit = _redact(text)
        return redacted or "", hit
    if key is not None and _names_secret(key):
        return "", True
    cleaned, changed = _cut_urls(text)
    if _redact_tokens(cleaned)[1]:
        return "", True
    return cleaned, changed


def _scrub(value: Any) -> tuple[Any, bool]:
    """*value* (JSON) with the secrets in it removed; whether any was.

    Each string goes through :func:`_clean_text` under the key that names
    it, and a number under a key named after a secret becomes ``null``
    (``true`` / ``false`` switch something and stay). Three shapes name a
    value from somewhere else than its own key: the ``value`` of a pair
    (``{"key": "Authorization", "value": …}``, ``{"header": …, "val":
    …}``), the default of a variable (``{"name": "api_key",
    "default_value": …}``) and the default, examples and allowed values of
    a schema property (``{"api_key": {"default": …}}``). The field that
    holds an entry's name (``key`` / ``name`` / ``header``) is a name,
    never a secret by being called ``key``.
    """

    def walk(node: Any, key: str | None) -> tuple[Any, bool]:
        if isinstance(node, str):
            return _clean_text(key, node)
        if isinstance(node, dict):
            pair_name = next(
                (node[k] for k in _PAIR_NAME_KEYS if isinstance(node.get(k), str)), None
            )
            # What the values of this object are named by: the entry's own
            # name, or the secret-named key the object sits under.
            named_by = (
                pair_name
                if pair_name is not None and _names_secret(pair_name)
                else key
                if key is not None and _names_secret(key)
                else None
            )
            changed = False
            out: dict[Any, Any] = {}
            for k, v in node.items():
                under = k if isinstance(k, str) else None
                if k in _PAIR_NAME_KEYS:
                    under = None
                elif k in _VALUE_KEYS and named_by is not None:
                    under = named_by
                out[k], hit = walk(v, under)
                changed = changed or hit
            return out, changed
        if isinstance(node, list):
            items = [walk(v, key) for v in node]
            return [v for v, _ in items], any(hit for _, hit in items)
        if (
            isinstance(node, (int, float))
            and not isinstance(node, bool)
            and key is not None
            and _names_secret(key)
        ):
            return None, True
        return node, False

    return walk(value, None)


def _clean_base_url(url: str | None) -> tuple[str | None, bool]:
    if url and _url_has_secret(_plain(url)):
        return _bare_url(_plain(url)) or None, True
    return url, False


# What of a connector's ``auth_config`` travels, per ``auth_type``: the
# settings the connector reads at call time (``core/tool/connector/adapter``)
# and the endpoints of an OAuth2 exchange. Everything else stays behind,
# whatever it is called: a user name, a client id, and any key this list
# does not know.
_AUTH_CONFIG_KEYS: dict[str, tuple[str, ...]] = {
    "none": (),
    "bearer": ("token_prefix",),
    "api_key": ("header_name",),
    "basic": (),
    "oauth2": ("token_url", "authorization_url", "scopes"),
}


def _carried_auth_config(auth_type: str | None, auth_config: Any) -> tuple[dict[str, Any], bool]:
    """The part of *auth_config* that travels, and whether anything was left behind."""
    if not isinstance(auth_config, dict):
        return {}, False
    allowed = _AUTH_CONFIG_KEYS.get(auth_type or "none", ())
    kept: dict[str, Any] = {}
    for key in allowed:
        value = auth_config.get(key)
        if isinstance(value, str) or (
            isinstance(value, list) and all(isinstance(item, str) for item in value)
        ):
            cleaned, _ = _scrub({key: value})
            if cleaned[key]:
                kept[key] = cleaned[key]
    left = any(
        value not in (None, "", [], {}) and kept.get(key) != value
        for key, value in auth_config.items()
    )
    return kept, left


def _clean_action(action: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """A connector action without the secrets in its path, description, schema and body."""
    path = str(action.get("path") or "")
    changed = False
    if _url_has_secret(_plain(f"https://host/{path.lstrip('/')}")):
        path, changed = strip_path_secrets(path) or "", True
    description, hit_description = _redact(action.get("description"))
    schema, hit_schema = _scrub(action.get("parameters_schema"))
    template, hit_template = _scrub(action.get("request_body_template"))
    cleaned = {
        **action,
        "path": path,
        "description": description,
        "parameters_schema": schema,
        "request_body_template": template,
    }
    return cleaned, changed or hit_description or hit_schema or hit_template


def _args_carry_secret(args: list[str]) -> bool:
    """Whether launch arguments carry a secret, by the address rule or this module's."""
    if launch_args_carry_secret(args):
        return True
    for index, arg in enumerate(args):
        if _secret_shaped(arg):
            return True
        name, has_value, value = arg.lstrip("-").partition("=")
        if not has_value:
            name, has_value, value = arg.partition(":")
        if has_value and value.strip() and _names_secret(name.strip()):
            return True
        if arg.startswith("-") and not has_value and index + 1 < len(args):
            following = args[index + 1]
            if not following.startswith("-") and _names_secret(arg.lstrip("-")):
                return True
    return False


def _clean_mcp_launch(
    command: str | None, args: list[str] | None
) -> tuple[str | None, list[str] | None, list[str]]:
    """A stdio server's command and arguments without credentials, and which were cut.

    The ``command`` column is one program; when more is written into it
    and that carries a secret (``run --token=…``, ``KEY=value run``) only
    the program stays. Arguments that carry a secret go as a whole: which
    of them is the secret's is not always knowable.
    """
    needs: list[str] = []
    if command:
        try:
            words = shlex.split(command)
        except ValueError:
            words = command.split()
        if len(words) > 1 and _args_carry_secret(words):
            program = next((w for w in words if not re.match(r"^[A-Za-z_][\w.\-]*=", w)), "")
            command = program if program and not _secret_shaped(program) else None
            needs.append("command")
        elif _secret_shaped(command):
            command = None
            needs.append("command")
    if args and _args_carry_secret(args):
        args = None
        needs.append("args")
    return command, args, needs


def _clean_mcp_address(
    url: str | None, args: list[str] | None, command: str | None = None
) -> tuple[str | None, list[str] | None, str | None, list[str]]:
    """An MCP server's URL, launch arguments and command without credentials, and which were cut.

    The strict address rule for the URL: any query string, user-info or
    token-shaped segment goes.
    """
    needs: list[str] = []
    if url and (url_carries_secret(url) or _webhook_cut(url) is not None):
        url = _webhook_cut(url) or strip_url_secrets(url)
        needs.append("url")
    command, args, cut = _clean_mcp_launch(command, args)
    return url, args, command, needs + cut


def _clean_names(names: list[str]) -> tuple[list[str], bool]:
    """Env var or header *names* without those that are a secret themselves."""
    kept = [name for name in names if not _secret_shaped(name)]
    return kept, len(kept) != len(names)


# The fields of a workflow step that name another resource by id.
_STEP_ID_FIELDS: dict[str, str] = {
    "agent_id": "agent",
    "connector_id": "connector",
    "server_id": "mcp_server",
    "kb_ids": "knowledge_base",
}


def _step_references(blueprint: Any) -> list[tuple[str, str]]:
    """``(kind, id)`` for every resource a step of *blueprint* names."""
    found: list[tuple[str, str]] = []
    nodes = blueprint.get("nodes") if isinstance(blueprint, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        data = node.get("data") if isinstance(node, dict) else None
        if not isinstance(data, dict):
            continue
        for field_name, kind in _STEP_ID_FIELDS.items():
            value = data.get(field_name)
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str) and item.strip():
                    found.append((kind, item.strip()))
    return found


def _clean_blueprint(blueprint: Any) -> tuple[Any, bool]:
    """A blueprint without secrets, ids of this instance and named people.

    Called once the ids of what travels have been replaced by references of
    the file. What is still a bare id then names something that does not
    travel; it is emptied like any opaque value (:func:`_scrub`), so a step
    that used it is left to be pointed at something. A Human Intervention
    step's assignee written out (a user id, a name, an email) is a person
    of the source and is emptied too; a ``{{variable}}`` stays.
    """
    cleaned, changed = _scrub(copy.deepcopy(blueprint))
    nodes = cleaned.get("nodes") if isinstance(cleaned, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        data = node.get("data") if isinstance(node, dict) else None
        if not isinstance(data, dict):
            continue
        assignee = data.get("assignee")
        if isinstance(assignee, str) and assignee.strip() and "{{" not in assignee:
            data["assignee"] = ""
            changed = True
        kb_ids = data.get("kb_ids")
        if isinstance(kb_ids, list):
            data["kb_ids"] = [i for i in kb_ids if i]
    return cleaned, changed


def _carried_modes(model_config: Any) -> dict[str, str]:
    """The tool-mode settings of *model_config* that hold a value the runtime reads."""
    if not isinstance(model_config, dict):
        return {}
    return {
        key: model_config[key]
        for key, values in _AGENT_MODES.items()
        if isinstance(model_config.get(key), str) and model_config[key] in values
    }


def _replace_ids(value: Any, mapping: dict[str, str]) -> Any:
    """*value* with every string that is a key of *mapping* replaced by what it maps to."""
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, dict):
        return {k: _replace_ids(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_ids(v, mapping) for v in value]
    return value


def _str_ids(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str) and v] if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


@dataclass
class _Collected:
    """The ids an export has met, per kind, in the order met."""

    ids: dict[str, list[str]] = field(default_factory=lambda: {kind: [] for kind in _KINDS})

    def add(self, kind: str, resource_id: Any) -> None:
        if kind in self.ids and isinstance(resource_id, str) and resource_id:
            if resource_id not in self.ids[kind]:
                self.ids[kind].append(resource_id)


def _connector_part(connector: Connector, ref: str) -> dict[str, Any]:
    needs: list[str] = []
    if connector.auth_type and connector.auth_type != "none":
        needs.append("credentials")
    if connector.type == "database":
        needs.append("db_config")

    base_url, hit = _clean_base_url(connector.base_url)
    if hit:
        needs.append("base_url")
    auth_config, left_behind = _carried_auth_config(connector.auth_type, connector.auth_config)
    if left_behind and "credentials" not in needs:
        needs.append("credentials")

    action_parts: list[dict[str, Any]] = []
    actions_scrubbed = False
    for position, action in enumerate(connector.actions or [], start=1):
        part, hit = _clean_action(
            {
                "ref": f"{ref}:action:{position}",
                "name": action.name,
                "description": action.description,
                "method": action.method,
                "path": action.path,
                "parameters_schema": action.parameters_schema,
                "request_body_template": action.request_body_template,
                "response_extract": action.response_extract,
                "requires_confirmation": bool(action.requires_confirmation),
            }
        )
        actions_scrubbed = actions_scrubbed or hit
        action_parts.append(part)
    if actions_scrubbed:
        needs.append("actions")

    return {
        "ref": ref,
        "name": connector.name,
        "description": _redact(connector.description)[0],
        "icon": connector.icon,
        "connector_type": connector.type,
        "base_url": base_url,
        "auth_type": connector.auth_type,
        "auth_config": auth_config or None,
        "actions": action_parts,
        "needs_configuration": needs,
    }


def _mcp_part(server: MCPServer, ref: str) -> dict[str, Any]:
    needs: list[str] = []
    stdio = server.transport == "stdio"
    # A name that is itself shaped like a secret is not a name to pass on.
    env_keys, _ = _clean_names(sorted(server.env) if isinstance(server.env, dict) else [])
    header_keys, _ = _clean_names(
        sorted(server.headers) if isinstance(server.headers, dict) else []
    )
    if server.env:
        needs.append("env")
    if server.headers:
        needs.append("headers")
    # What a transport does not use is not written: a URL server's stale
    # command line, a stdio server's stale URL.
    url, args, command, cut = _clean_mcp_address(
        None if stdio else server.url,
        [str(a) for a in server.args] if stdio and isinstance(server.args, list) else None,
        server.command if stdio else None,
    )
    needs.extend(cut)
    if server.working_dir:
        # A path of the source machine: not written, and said to be missing.
        needs.append("working_dir")
    return {
        "ref": ref,
        "name": server.name,
        "description": _redact(server.description)[0],
        "transport": server.transport,
        "command": command,
        "args": args,
        "url": url,
        "env_keys": env_keys,
        "header_keys": header_keys,
        "needs_configuration": needs,
    }


async def export_agent_bundle(
    db: AsyncSession,
    user: User,
    agent_id: str,
    *,
    workflow_ids: list[str] | None = None,
) -> dict[str, Any]:
    """The bundle of *user*'s agent *agent_id*, as the document to download.

    *workflow_ids* adds workflows to carry with it (an agent does not name
    workflows itself; a skill of it may). Only the agent's owner may export
    it: 403 ``export_denied`` for an agent the user can see but does not
    own, 404 ``agent_not_found`` for one they cannot.
    """
    from fim_one.core.workflow.run_service import decrypt_workflow_env

    if "\x00" in agent_id:
        raise AppError("agent_not_found", status_code=404)
    workflow_ids = [i for i in workflow_ids or [] if "\x00" not in i]
    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is not None and agent.user_id != user.id:
        clause, _, _ = await resolve_visibility(Agent, user.id, "agent", db)
        visible = (
            await db.execute(select(Agent.id).where(Agent.id == agent_id, clause))
        ).scalar_one_or_none()
        if visible is None:
            agent = None
    if agent is None:
        raise AppError("agent_not_found", status_code=404)
    if agent.user_id != user.id:
        raise AppError(
            "export_denied", status_code=403, detail="Only the owner can export this resource"
        )

    skills_on = await is_feature_enabled(db, SETTING_FEATURE_SKILLS)
    workflows_on = await is_feature_enabled(db, SETTING_FEATURE_WORKFLOWS)

    found = _Collected()
    for sid in _str_ids(agent.skill_ids) if skills_on else []:
        found.add("skill", sid)
    for cid in _str_ids(agent.connector_ids):
        found.add("connector", cid)
    for mid in _str_ids(agent.mcp_server_ids):
        found.add("mcp_server", mid)
    for kid in _str_ids(agent.kb_ids):
        found.add("knowledge_base", kid)
    for wid in (workflow_ids or []) if workflows_on else []:
        found.add("workflow", wid)

    # The exporter's skills that are bound to the agent from their side.
    bound_skills = (
        (
            await db.execute(
                select(Skill.id, Skill.resource_refs).where(
                    Skill.user_id == user.id, Skill.resource_refs.is_not(None)
                )
            )
        ).all()
        if skills_on
        else []
    )
    for skill_id, bound in bound_skills:
        if any(
            isinstance(r, dict) and r.get("type") == "agent" and r.get("id") == agent.id
            for r in (bound if isinstance(bound, list) else [])
        ):
            found.add("skill", skill_id)

    async def owned(kind: str, options: tuple[Any, ...] = ()) -> dict[str, Any]:
        ids = found.ids[kind]
        if not ids:
            return {}
        model = _KINDS[kind]
        rows = (
            await db.execute(
                select(model).options(*options).where(model.id.in_(ids), model.user_id == user.id)
            )
        ).scalars()
        return {row.id: row for row in rows}

    # Skills first, then the workflows they and the caller name, then what
    # those workflows use: each step can add to the kinds after it.
    skills = await owned("skill")
    # An agent other than the exported one does not travel, and neither
    # does what that agent uses.
    other_agents: list[str] = []
    for skill in skills.values():
        for ref in skill.resource_refs or []:
            if not isinstance(ref, dict):
                continue
            ref_id = ref.get("id")
            if ref.get("type") == "agent":
                if isinstance(ref_id, str) and ref_id != agent.id and ref_id not in other_agents:
                    other_agents.append(ref_id)
            elif workflows_on or ref.get("type") != "workflow":
                found.add(str(ref.get("type")), ref_id)
    workflows = await owned("workflow")
    # What the steps name themselves.
    for workflow in workflows.values():
        for kind, resource_id in _step_references(workflow.blueprint):
            if kind != "agent":
                found.add(kind, resource_id)
            elif resource_id != agent.id and resource_id not in other_agents:
                other_agents.append(resource_id)
    connectors = await owned("connector", (selectinload(Connector.actions),))
    servers = await owned("mcp_server")
    kbs = await owned("knowledge_base")
    included: dict[str, dict[str, Any]] = {
        "skill": skills,
        "workflow": workflows,
        "connector": connectors,
        "mcp_server": servers,
        "knowledge_base": kbs,
    }

    # What is referenced and not the exporter's own: named only when they can see it.
    omitted: list[dict[str, Any]] = []
    # The current names of what does not travel and the exporter can see.
    visible_names: dict[str, str] = {}
    for kind, model in _KINDS.items():
        missing = [i for i in found.ids[kind] if i not in included[kind]]
        if not missing:
            continue
        clause, _, _ = await resolve_visibility(model, user.id, kind, db)
        names = dict(
            (await db.execute(select(model.id, model.name).where(model.id.in_(missing), clause)))
            .tuples()
            .all()
        )
        visible_names.update(names)
        omitted.extend({"type": kind, "name": names.get(i)} for i in missing)
    if other_agents:
        clause, _, _ = await resolve_visibility(Agent, user.id, "agent", db)
        agent_names = dict(
            (
                await db.execute(
                    select(Agent.id, Agent.name).where(Agent.id.in_(other_agents), clause)
                )
            )
            .tuples()
            .all()
        )
        visible_names.update(agent_names)
        omitted.extend({"type": "agent", "name": agent_names.get(i)} for i in other_agents)

    # A reference local to the file for everything that travels.
    refs: dict[str, str] = {agent.id: "agent:1"}
    for kind, rows in included.items():
        for position, resource_id in enumerate(
            [i for i in found.ids[kind] if i in rows], start=1
        ):
            refs[resource_id] = f"{kind}:{position}"
    # A workflow step names a connector's action by id as well.
    for connector in connectors.values():
        for position, action in enumerate(connector.actions or [], start=1):
            refs[action.id] = f"{refs[connector.id]}:action:{position}"

    def carried(kind: str, ids: Any) -> list[str]:
        return [refs[i] for i in _str_ids(ids) if i in included[kind]]

    model_config = agent.model_config_json if isinstance(agent.model_config_json, dict) else {}
    # What the agent had that is the source's own and does not travel.
    agent_needs: list[str] = []
    if any(k for k in model_config if k not in _AGENT_MODEL_KEYS and k != "notifications"):
        agent_needs.append("model")
    if agent.sandbox_config:
        agent_needs.append("sandbox")
    if agent.approval_channel_id or model_config.get("notifications"):
        agent_needs.append("channels")
    grounding_config, grounding_cut = _scrub(agent.grounding_config)
    if grounding_cut:
        agent_needs.append("grounding")
    # Text the author wrote travels as written. Where it holds something
    # shaped like a secret the exporter is told, and nothing is changed.
    review: list[dict[str, str]] = []
    if _holds_secret(agent.instructions):
        review.append({"type": "agent", "name": agent.name, "field": "instructions"})
    agent_part = {
        "ref": refs[agent.id],
        "name": agent.name,
        "icon": agent.icon,
        "description": _redact(agent.description)[0],
        "instructions": agent.instructions,
        "execution_mode": agent.execution_mode,
        "model_config_json": _carried_modes(model_config) or None,
        "tool_categories": (
            [c for c in agent.tool_categories if c in _TOOL_CATEGORIES]
            if isinstance(agent.tool_categories, list)
            else None
        ),
        "suggested_prompts": (
            [_redact(prompt)[0] for prompt in agent.suggested_prompts if isinstance(prompt, str)]
            if isinstance(agent.suggested_prompts, list)
            else None
        ),
        "compact_instructions": _redact(agent.compact_instructions)[0],
        "grounding_config": grounding_config,
        "confirmation_mode": agent.confirmation_mode,
        "confirmation_approver_scope": agent.confirmation_approver_scope,
        "require_confirmation_for_all": bool(agent.require_confirmation_for_all),
        "suggest_followups": bool(agent.suggest_followups),
        "skill_refs": [refs[i] for i in found.ids["skill"] if i in skills],
        "connector_refs": carried("connector", agent.connector_ids),
        "mcp_server_refs": carried("mcp_server", agent.mcp_server_ids),
        "kb_refs": carried("knowledge_base", agent.kb_ids),
        "needs_configuration": agent_needs,
    }

    skill_parts: list[dict[str, Any]] = []
    for skill_id in found.ids["skill"]:
        skill = skills.get(skill_id)
        if skill is None:
            continue
        skill_refs: list[dict[str, Any]] = []
        for ref in skill.resource_refs or []:
            if not isinstance(ref, dict) or not isinstance(ref.get("type"), str):
                continue
            ref_id = ref.get("id")
            entry: dict[str, Any] = {"type": ref["type"]}
            alias = ref.get("alias")
            if ref_id in refs:
                entry["ref"] = refs[ref_id]
                entry["name"] = ref.get("name")
                entry["alias"] = _redact(alias)[0] if isinstance(alias, str) else None
            elif ref_id in visible_names:
                # Not travelling, and the exporter can see it: by its name.
                entry["name"] = visible_names[ref_id]
                entry["alias"] = _redact(alias)[0] if isinstance(alias, str) else None
            # Otherwise the name kept on the skill is a snapshot of an asset
            # the exporter cannot see (any longer): the type alone travels.
            skill_refs.append(entry)
        for field_name in ("content", "script"):
            if _holds_secret(getattr(skill, field_name)):
                review.append({"type": "skill", "name": skill.name, "field": field_name})
        skill_parts.append(
            {
                "ref": refs[skill.id],
                "name": skill.name,
                "description": _redact(skill.description)[0],
                "content": skill.content,
                "script": skill.script,
                "script_type": skill.script_type,
                "resource_refs": skill_refs,
            }
        )

    workflow_parts: list[dict[str, Any]] = []
    for workflow_id in found.ids["workflow"]:
        workflow = workflows.get(workflow_id)
        if workflow is None:
            continue
        blueprint, blueprint_scrubbed = _clean_blueprint(
            _replace_ids(workflow.blueprint or {}, refs)
        )
        input_schema, hit_input = _scrub(workflow.input_schema)
        output_schema, hit_output = _scrub(workflow.output_schema)
        env_keys = sorted(decrypt_workflow_env(workflow))
        workflow_needs = (["env"] if env_keys else []) + (
            ["steps"] if blueprint_scrubbed or hit_input or hit_output else []
        )
        workflow_parts.append(
            {
                "ref": refs[workflow.id],
                "name": workflow.name,
                "icon": workflow.icon,
                "description": _redact(workflow.description)[0],
                "blueprint": blueprint,
                "input_schema": input_schema,
                "output_schema": output_schema,
                "env_keys": env_keys,
                "needs_configuration": workflow_needs,
            }
        )

    bundle = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "agent": agent_part,
        "skills": skill_parts,
        "workflows": workflow_parts,
        "connectors": [
            _connector_part(connectors[i], refs[i])
            for i in found.ids["connector"]
            if i in connectors
        ],
        "mcp_servers": [
            _mcp_part(servers[i], refs[i]) for i in found.ids["mcp_server"] if i in servers
        ],
        "knowledge_bases": [
            {
                "ref": refs[i],
                "name": kbs[i].name,
                "description": _redact(kbs[i].description)[0],
                "chunk_strategy": kbs[i].chunk_strategy,
                "chunk_size": kbs[i].chunk_size,
                "chunk_overlap": kbs[i].chunk_overlap,
                "retrieval_mode": kbs[i].retrieval_mode,
            }
            for i in found.ids["knowledge_base"]
            if i in kbs
        ],
        "omitted": omitted,
        "review": review,
    }
    # A file an import would refuse is not handed out.
    _parse(bundle)
    return bundle


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


@dataclass
class ImportedAsset:
    type: str
    id: str
    name: str
    # The name in the file, when the importer already had one by that name.
    renamed_from: str | None = None
    needs_configuration: list[str] = field(default_factory=list)


@dataclass
class ImportWarning:
    """Something the importer should know, as a code and what it is about.

    ``skill_reference_missing`` (``skill``, ``type``, ``name``): a skill
    names an asset that is not in the file. ``workflow_reference_unresolved``
    (``workflow``, ``node``, ``type``): a step names an asset that could
    not be resolved.
    """

    code: str
    args: dict[str, str] = field(default_factory=dict)


@dataclass
class ImportResult:
    agent_id: str
    created: list[ImportedAsset]
    warnings: list[ImportWarning]
    omitted: list[dict[str, Any]]


def _invalid(detail: str) -> AppError:
    return AppError(
        "bundle_invalid", status_code=422, detail=detail, detail_args={"reason": detail}
    )


def _parse(raw: Any) -> BundleFile:
    """*raw* as a bundle of a version this instance reads, or the refusal."""
    if not isinstance(raw, dict) or raw.get("format") != BUNDLE_FORMAT:
        raise AppError(
            "bundle_invalid_format",
            status_code=400,
            detail="This file is not a FIM One asset bundle.",
        )
    version = raw.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or not 1 <= version <= BUNDLE_VERSION:
        raise AppError(
            "bundle_unsupported_version",
            status_code=400,
            detail=(
                f"This bundle is version {version!r}; this instance reads versions "
                f"1 to {BUNDLE_VERSION}."
            ),
            detail_args={"version": str(version), "supported": str(BUNDLE_VERSION)},
        )
    try:
        bundle = BundleFile.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise _invalid(f"{where}: {first['msg']}") from None
    assets = 1 + sum(
        len(items)
        for items in (
            bundle.skills,
            bundle.workflows,
            bundle.connectors,
            bundle.mcp_servers,
            bundle.knowledge_bases,
        )
    )
    if assets > MAX_ASSETS:
        raise _invalid(f"the bundle holds {assets} assets; the limit is {MAX_ASSETS}")
    action_count = sum(len(connector.actions) for connector in bundle.connectors)
    if action_count > MAX_ACTIONS:
        raise _invalid(
            f"the bundle holds {action_count} connector actions; the limit is {MAX_ACTIONS}"
        )
    return bundle


# One import at a time per importer in this process: the second reads the
# names the first has taken. Across processes the row lock taken inside
# :func:`import_bundle` does the same on PostgreSQL.
_import_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _import_lock(user_id: str) -> asyncio.Lock:
    lock = _import_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _import_locks[user_id] = lock
    return lock


class _Names:
    """Names the importer already uses, per kind, and the next free one."""

    def __init__(self) -> None:
        self._taken: dict[str, set[str]] = {}

    async def load(self, db: AsyncSession, kind: str, model: Any, user_id: str) -> None:
        rows = await db.execute(select(model.name).where(model.user_id == user_id))
        self._taken[kind] = {name for (name,) in rows.all()}

    def free(self, kind: str, name: str) -> str:
        taken = self._taken.setdefault(kind, set())
        candidate, attempt = name, 1
        while candidate in taken:
            suffix = " (imported)" if attempt == 1 else f" (imported {attempt})"
            candidate = name[: 200 - len(suffix)] + suffix
            attempt += 1
        taken.add(candidate)
        return candidate


async def import_bundle(db: AsyncSession, user: User, raw: Any) -> ImportResult:
    """Create what the bundle *raw* holds as *user*'s own. Commits once, or not at all.

    Imports of one user run one after another, so that a name the first
    took is seen by the second and gets ``(imported)`` appended: by a lock
    in this process, and on PostgreSQL by a lock on the importer's row
    that holds until the commit, which also covers several server
    processes. On SQLite with several processes two imports that arrive
    together can still both keep a name.
    """
    bundle = _parse(raw)
    async with _import_lock(user.id):
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(
                select(User.id).where(User.id == user.id).with_for_update(key_share=True)
            )
        return await _import_parsed(db, user, bundle)


async def _import_parsed(db: AsyncSession, user: User, bundle: BundleFile) -> ImportResult:
    from fim_one.core.security.encryption import encrypt_credential
    from fim_one.core.security.mcp import validate_stdio_command
    from fim_one.core.workflow import parse_blueprint, resolve_blueprint_references
    from fim_one.web.api.agents import _validate_distinct_tool_names
    from fim_one.web.api.mcp_servers import _enforce_stdio_policy, _validate_mcp_url
    from fim_one.web.api.workflows import ensure_assignees_valid, normalize_blueprint

    for held, setting, module in (
        (bundle.skills, SETTING_FEATURE_SKILLS, "Skills"),
        (bundle.workflows, SETTING_FEATURE_WORKFLOWS, "Workflows"),
    ):
        if held and not await is_feature_enabled(db, setting):
            raise AppError(
                "bundle_module_disabled",
                status_code=400,
                detail=(
                    f"This bundle holds {module.lower()} and the {module} module is switched "
                    "off on this instance. Ask an administrator to switch it on."
                ),
                detail_args={"module": module.lower()},
            )

    # Every reference is local to the file: unique, and pointing at a part of it.
    new_ids: dict[str, str] = {bundle.agent.ref: str(uuid.uuid4())}
    parts: dict[str, list[Any]] = {
        "skill": list(bundle.skills),
        "workflow": list(bundle.workflows),
        "connector": list(bundle.connectors),
        "mcp_server": list(bundle.mcp_servers),
        "knowledge_base": list(bundle.knowledge_bases),
    }
    kind_of: dict[str, str] = {bundle.agent.ref: "agent"}
    for kind, items in parts.items():
        for item in items:
            if item.ref in new_ids:
                raise _invalid(f"reference {item.ref!r} is used twice")
            new_ids[item.ref] = str(uuid.uuid4())
            kind_of[item.ref] = kind
    for conn in bundle.connectors:
        for bundle_action in conn.actions:
            if bundle_action.ref is None:
                continue
            if bundle_action.ref in new_ids:
                raise _invalid(f"reference {bundle_action.ref!r} is used twice")
            new_ids[bundle_action.ref] = str(uuid.uuid4())
            kind_of[bundle_action.ref] = "connector_action"

    def resolve(refs: list[str], kind: str, where: str) -> list[str]:
        out: list[str] = []
        for ref in refs:
            if kind_of.get(ref) != kind:
                raise _invalid(f"{where} names {ref!r}, which is not a {kind} of this bundle")
            if new_ids[ref] not in out:
                out.append(new_ids[ref])
        return out

    connector_ids = resolve(bundle.agent.connector_refs, "connector", "agent.connector_refs")
    mcp_server_ids = resolve(bundle.agent.mcp_server_refs, "mcp_server", "agent.mcp_server_refs")
    kb_ids = resolve(bundle.agent.kb_refs, "knowledge_base", "agent.kb_refs")
    skill_ids = resolve(bundle.agent.skill_refs, "skill", "agent.skill_refs")

    names = _Names()
    await names.load(db, "agent", Agent, user.id)
    for kind, model in _KINDS.items():
        await names.load(db, kind, model, user.id)

    created: list[ImportedAsset] = []
    warnings: list[ImportWarning] = []

    async def add(
        kind: str, action: str, audit_type: str, row: Any, original: str, needs: list[str]
    ) -> None:
        db.add(row)
        await record_resource(db, user, action, audit_type, row, detail="imported from a bundle")
        created.append(
            ImportedAsset(
                type=kind,
                id=row.id,
                name=row.name,
                renamed_from=original if row.name != original else None,
                needs_configuration=needs,
            )
        )

    def checked(model: type[BaseModel], where: str, **values: Any) -> Any:
        try:
            return model(**values)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(part) for part in first["loc"])
            raise _invalid(f"{where}{'.' + loc if loc else ''}: {first['msg']}") from None

    # -- knowledge bases: the definition, no documents ---------------------------
    for kb in bundle.knowledge_bases:
        body = checked(
            KBCreate,
            f"knowledge base {kb.name!r}",
            name=names.free("knowledge_base", kb.name),
            description=_redact(kb.description)[0],
            chunk_strategy=kb.chunk_strategy,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
            retrieval_mode=kb.retrieval_mode,
        )
        await add(
            "knowledge_base",
            actions.KB_CREATE,
            "kb",
            KnowledgeBase(
                id=new_ids[kb.ref],
                user_id=user.id,
                name=body.name,
                description=body.description,
                chunk_strategy=body.chunk_strategy,
                chunk_size=body.chunk_size,
                chunk_overlap=body.chunk_overlap,
                retrieval_mode=body.retrieval_mode,
                status="active",
            ),
            kb.name,
            ["documents"],
        )

    # -- connectors: no credential, whatever the file says -----------------------
    for conn in bundle.connectors:
        body = checked(
            ConnectorImportRequest,
            f"connector {conn.name!r}",
            name=names.free("connector", conn.name),
            description=_redact(conn.description)[0],
            icon=conn.icon,
            connector_type=conn.connector_type,
            base_url=conn.base_url,
            auth_type=conn.auth_type,
            auth_config=conn.auth_config,
            actions=[a.model_dump() for a in conn.actions],
        )
        # No credential comes in with a bundle, whatever was written into the file.
        clean_auth_config, _ = _carried_auth_config(body.auth_type, body.auth_config)
        base_url, base_url_cut = _clean_base_url(body.base_url)
        cleaned_actions = [_clean_action(a.model_dump()) for a in body.actions]
        needs = [n for n in conn.needs_configuration if n in ("base_url", "actions")]
        if base_url_cut and "base_url" not in needs:
            needs.append("base_url")
        if any(hit for _, hit in cleaned_actions) and "actions" not in needs:
            needs.append("actions")
        if body.auth_type and body.auth_type != "none":
            needs.append("credentials")
        if body.connector_type == "database":
            needs.append("db_config")
        elif not base_url and "base_url" not in needs:
            needs.append("base_url")
        connector = Connector(
            id=new_ids[conn.ref],
            user_id=user.id,
            name=body.name,
            description=body.description,
            icon=body.icon,
            type=body.connector_type,
            base_url=base_url,
            auth_type=body.auth_type,
            auth_config=clean_auth_config or None,
            status="draft",
        )
        await add("connector", actions.CONNECTOR_CREATE, "connector", connector, conn.name, needs)
        for (action, _), source in zip(cleaned_actions, conn.actions, strict=True):
            db.add(
                ConnectorAction(
                    id=new_ids[source.ref] if source.ref is not None else str(uuid.uuid4()),
                    connector_id=connector.id,
                    name=action["name"],
                    description=action["description"],
                    method=action["method"],
                    path=action["path"],
                    parameters_schema=action["parameters_schema"],
                    request_body_template=action["request_body_template"],
                    response_extract=action["response_extract"],
                    requires_confirmation=action["requires_confirmation"],
                )
            )

    # -- MCP servers: the create endpoint's rules, and no env or header value -----
    for srv in bundle.mcp_servers:
        stdio = srv.transport == "stdio"
        # A row holds what its transport uses: no command line on a URL
        # server, where only the stdio rule would stand between it and a
        # process, and no URL on a stdio server.
        clean_url, clean_args, clean_command, address_cut = _clean_mcp_address(
            None if stdio else srv.url,
            srv.args if stdio else None,
            srv.command if stdio else None,
        )
        env_keys, env_cut = _clean_names(srv.env_keys)
        header_keys, headers_cut = _clean_names(srv.header_keys)
        body = checked(
            MCPServerCreate,
            f"MCP server {srv.name!r}",
            name=names.free("mcp_server", srv.name),
            description=_redact(srv.description)[0],
            transport=srv.transport,
            command=clean_command,
            args=clean_args,
            url=clean_url,
            env=dict.fromkeys(env_keys, "") or None,
            headers=dict.fromkeys(header_keys, "") or None,
        )
        _enforce_stdio_policy(body.transport, user)
        _validate_mcp_url(body.transport, body.url)
        if body.transport == "stdio" and body.command:
            try:
                validate_stdio_command(body.command)
            except ValueError as exc:
                raise AppError(
                    "stdio_command_not_allowed", status_code=400, detail=str(exc)
                ) from exc
        needs = [
            n
            for n in srv.needs_configuration
            if n in ("url", "args", "command", "working_dir", "env", "headers")
        ]
        needs.extend(n for n in address_cut if n not in needs)
        if (body.env or env_cut) and "env" not in needs:
            needs.append("env")
        if (body.headers or headers_cut) and "headers" not in needs:
            needs.append("headers")
        await add(
            "mcp_server",
            actions.MCP_SERVER_CREATE,
            "mcp_server",
            MCPServer(
                id=new_ids[srv.ref],
                user_id=user.id,
                name=body.name,
                description=body.description,
                transport=body.transport,
                command=body.command,
                args=body.args,
                env=body.env,
                url=body.url,
                headers=body.headers,
                # Switched off until it is configured: an agent would only fail on it.
                is_active=not needs,
                allow_fallback=False,
            ),
            srv.name,
            needs,
        )
    await db.flush()

    # -- the agent ----------------------------------------------------------------
    model_config = bundle.agent.model_config_json or {}
    for mode_key, mode_values in _AGENT_MODES.items():
        if mode_key in model_config and model_config[mode_key] not in mode_values:
            raise _invalid(
                f"agent.model_config_json.{mode_key}: must be one of {', '.join(mode_values)}"
            )
    unknown_categories = [
        c for c in bundle.agent.tool_categories or [] if c not in _TOOL_CATEGORIES
    ]
    if unknown_categories:
        raise _invalid(
            "agent.tool_categories: not a tool category: "
            + ", ".join(repr(c)[:60] for c in unknown_categories[:5])
        )
    grounding_config, grounding_cut = _scrub(bundle.agent.grounding_config)
    agent_body = checked(
        AgentCreate,
        "agent",
        name=names.free("agent", bundle.agent.name),
        icon=bundle.agent.icon,
        description=_redact(bundle.agent.description)[0],
        instructions=bundle.agent.instructions,
        model_config_json=_carried_modes(model_config) or None,
        tool_categories=bundle.agent.tool_categories,
        suggested_prompts=(
            [_redact(prompt)[0] for prompt in bundle.agent.suggested_prompts]
            if bundle.agent.suggested_prompts is not None
            else None
        ),
        kb_ids=kb_ids or None,
        connector_ids=connector_ids or None,
        mcp_server_ids=mcp_server_ids or None,
        grounding_config=grounding_config,
        execution_mode=bundle.agent.execution_mode,
        compact_instructions=_redact(bundle.agent.compact_instructions)[0],
        confirmation_mode=bundle.agent.confirmation_mode,
        confirmation_approver_scope=bundle.agent.confirmation_approver_scope,
        require_confirmation_for_all=bundle.agent.require_confirmation_for_all,
        suggest_followups=bundle.agent.suggest_followups,
    )
    await _validate_distinct_tool_names(
        db, connector_ids=agent_body.connector_ids, mcp_server_ids=agent_body.mcp_server_ids
    )
    agent = Agent(
        id=new_ids[bundle.agent.ref],
        user_id=user.id,
        name=agent_body.name,
        icon=agent_body.icon,
        description=agent_body.description,
        instructions=agent_body.instructions,
        model_config_json=agent_body.model_config_json,
        tool_categories=agent_body.tool_categories,
        suggested_prompts=agent_body.suggested_prompts,
        kb_ids=agent_body.kb_ids,
        connector_ids=agent_body.connector_ids,
        mcp_server_ids=agent_body.mcp_server_ids,
        skill_ids=skill_ids or None,
        grounding_config=agent_body.grounding_config,
        execution_mode=agent_body.execution_mode,
        compact_instructions=agent_body.compact_instructions,
        confirmation_mode=agent_body.confirmation_mode,
        confirmation_approver_scope=agent_body.confirmation_approver_scope,
        require_confirmation_for_all=agent_body.require_confirmation_for_all,
        suggest_followups=agent_body.suggest_followups,
        status="draft",
    )
    await add(
        "agent",
        actions.AGENT_CREATE,
        "agent",
        agent,
        bundle.agent.name,
        [
            n
            for n in dict.fromkeys(
                [*bundle.agent.needs_configuration, *(["grounding"] if grounding_cut else [])]
            )
            if n in ("model", "sandbox", "channels", "grounding")
        ],
    )

    # -- skills ---------------------------------------------------------------------
    for sk in bundle.skills:
        stored_refs: list[dict[str, Any]] = []
        for ref in sk.resource_refs:
            entry: dict[str, Any] = {
                "type": ref.type,
                "name": ref.name,
                "alias": _redact(ref.alias)[0],
            }
            if ref.ref is not None:
                if kind_of.get(ref.ref) != ref.type:
                    raise _invalid(
                        f"skill {sk.name!r} names {ref.ref!r}, which is not a {ref.type} "
                        "of this bundle"
                    )
                entry["id"] = new_ids[ref.ref]
            else:
                warnings.append(
                    ImportWarning(
                        "skill_reference_missing",
                        {"skill": sk.name, "type": ref.type, "name": ref.name or ""},
                    )
                )
            stored_refs.append(entry)
        skill_body = checked(
            SkillCreate,
            f"skill {sk.name!r}",
            name=names.free("skill", sk.name),
            description=_redact(sk.description)[0],
            content=sk.content,
            script=sk.script,
            script_type=sk.script_type,
            resource_refs=stored_refs or None,
        )
        await add(
            "skill",
            actions.SKILL_CREATE,
            "skill",
            Skill(
                id=new_ids[sk.ref],
                user_id=user.id,
                name=skill_body.name,
                description=skill_body.description,
                content=skill_body.content,
                script=skill_body.script,
                script_type=skill_body.script_type,
                is_active=True,
                resource_refs=skill_body.resource_refs,
                status="draft",
            ),
            sk.name,
            [],
        )
    await db.flush()

    # -- workflows: the blueprint goes through what every saved blueprint does ------
    for wf in bundle.workflows:
        if not (wf.blueprint or {}).get("nodes"):
            raise AppError(
                "import_invalid_blueprint",
                status_code=400,
                detail=f"Workflow '{wf.name}' has no steps.",
            )
        # Cleaned as an export cleans it, before the references of the file
        # become ids: an id or a credential written into the file by hand
        # does not come in.
        clean_blueprint, blueprint_cut = _clean_blueprint(wf.blueprint)
        blueprint = normalize_blueprint(_replace_ids(clean_blueprint, new_ids))
        await ensure_assignees_valid(db, blueprint, user=user, org_id=None)
        try:
            parsed = parse_blueprint(blueprint)
        except Exception:
            raise AppError(
                "import_invalid_blueprint",
                status_code=400,
                detail=f"Workflow '{wf.name}' has a blueprint that cannot be read.",
            ) from None
        resolution = await resolve_blueprint_references(parsed, db, user.id)
        warnings.extend(
            ImportWarning(
                "workflow_reference_unresolved",
                {"workflow": wf.name, "node": missing.node_id, "type": missing.resource_type},
            )
            for missing in resolution.unresolved
        )
        input_schema, hit_input = _scrub(wf.input_schema)
        output_schema, hit_output = _scrub(wf.output_schema)
        needs = (["env"] if wf.env_keys else []) + (
            ["steps"]
            if "steps" in wf.needs_configuration or blueprint_cut or hit_input or hit_output
            else []
        )
        workflow = Workflow(
            id=new_ids[wf.ref],
            user_id=user.id,
            name=names.free("workflow", wf.name),
            icon=wf.icon,
            description=_redact(wf.description)[0],
            blueprint=blueprint,
            input_schema=input_schema,
            output_schema=output_schema,
            status="draft",
        )
        if wf.env_keys:
            workflow.env_vars_blob = encrypt_credential(dict.fromkeys(wf.env_keys, ""))
        await add("workflow", actions.WORKFLOW_CREATE, "workflow", workflow, wf.name, needs)

    await db.commit()
    return ImportResult(
        agent_id=agent.id,
        created=created,
        warnings=warnings,
        omitted=[o.model_dump() for o in bundle.omitted],
    )
