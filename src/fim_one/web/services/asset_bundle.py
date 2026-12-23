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
action's path, schema and body, ``grounding_config``, a launch command):
by the name of the field and by the shape of the value. A *strong* name
(``password``, ``token``, ``api_key``, ``client_secret``, ``Authorization``
…, :func:`_name_tier`) empties whatever is under it, a number included. A
*weak* name (``signature``, ``cert``, ``pin``, ``pass``, ``webhook_url``
…) and a neutral one keep the value unless it has the shape of a
credential (:func:`_secret_shaped`: a known token prefix or a JWT, a PEM
private key, ``Basic`` / ``Bearer`` with a credential, a connection string
with a password, user-info in a URL, a webhook whose path holds its token,
a query parameter named after a secret). In a description, a label or a
prompt only the recognised part is replaced by :data:`REMOVED`. A UUID, a
hex or other long id, an inline image and a short secret with no shape
under a neutral or weak name are not recognised and travel; a long opaque
value of them is listed under ``review`` with its path (:func:`_suspicious`).
Every value emptied or replaced is listed per asset under ``cut``, as its
JSON path, and the import result repeats it; nothing keeps it after that,
so exporting the imported asset again does not list the fields still
empty. An id of a row of the source
instance is taken out wherever it is written (:func:`_drop_instance_ids`).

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
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.oauth2.config import OAuthClientConfig

from fim_one.core.assembly.mcp_address import (
    has_token_shape,
    launch_args_carry_secret,
    names_a_secret,
    strip_url_secrets,
    url_carries_secret,
)
from fim_one.core.assembly.visibility import resolve_visibility
from fim_one.core.audit import actions
from fim_one.db.models.agent import Agent
from fim_one.db.models.connector import Connector, ConnectorAction
from fim_one.db.models.knowledge_base import KnowledgeBase
from fim_one.db.models.mcp_server import MCPServer
from fim_one.db.models.skill import Skill
from fim_one.db.models.user import User
from fim_one.db.models.workflow import Workflow
from fim_one.web.audit_events import record_resource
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
    "ImportResult",
    "ImportWarning",
    "ImportedAsset",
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
MAX_ACTIONS_PER_CONNECTOR = 300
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


# The longest JSON path recorded for a cut or a value to review, and how
# many an asset lists.
_MAX_PATH = 300
_MAX_CUTS = 5000


class _Asset(_Part):
    # Where the export emptied or replaced a value: the fields to fill again.
    cut: list[Annotated[str, Field(max_length=_MAX_PATH)]] = Field(
        default_factory=list, max_length=_MAX_CUTS
    )


class BundleSkillRef(_Part):
    """A resource a skill names: by ``ref`` when it is in the file, by name alone when not."""

    type: str = Field(max_length=30)
    ref: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    alias: str | None = Field(default=None, max_length=200)


class BundleSkill(_Asset):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    content: str = ""
    script: str | None = None
    script_type: Literal["python", "shell"] | None = None
    resource_refs: list[BundleSkillRef] = Field(default_factory=list, max_length=200)


class BundleWorkflow(_Asset):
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


class BundleConnector(_Asset):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    icon: str | None = Field(default=None, max_length=100)
    connector_type: str = Field(pattern=r"^(api|database)$")
    base_url: str | None = Field(default=None, max_length=500)
    auth_type: str = Field(default="none", max_length=20)
    auth_config: dict[str, Any] | None = None
    # With ``auth_type`` "oauth2": the endpoints and scope, no client.
    oauth_config: dict[str, Any] | None = None
    actions: list[BundleAction] = Field(default_factory=list, max_length=MAX_ACTIONS_PER_CONNECTOR)
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleMCPServer(_Asset):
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
    auth_type: Literal["none", "oauth2"] = "none"
    oauth_config: dict[str, Any] | None = None
    needs_configuration: list[str] = Field(default_factory=list, max_length=20)


class BundleKnowledgeBase(_Asset):
    ref: str = _Ref
    name: str = _Name
    description: str | None = None
    chunk_strategy: str = Field(default="recursive", max_length=20)
    chunk_size: int = 1000
    chunk_overlap: int = 200
    retrieval_mode: str = Field(default="hybrid", max_length=20)


class BundleAgent(_Asset):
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


@dataclass
class _Found:
    """Where cleaning one asset cut something, and what it left that looks odd.

    ``cut``: the JSON path of every value emptied or replaced, written into
    the file so the importer knows which fields to fill again. ``review``:
    the paths of values left as they are that look like a key without
    being recognised as one (:func:`_suspicious`).
    """

    cut: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)

    def add_cut(self, path: str) -> None:
        path = path[:_MAX_PATH] or "(value)"
        if path not in self.cut and len(self.cut) < _MAX_CUTS:
            self.cut.append(path)

    def add_review(self, path: str) -> None:
        path = path[:_MAX_PATH] or "(value)"
        if path not in self.review and path not in self.cut and len(self.review) < _MAX_CUTS:
            self.review.append(path)


def _at(path: str, key: Any) -> str:
    return f"{path}.{key}" if path else str(key)


# Two strengths of name. A value under a *strong* name is a secret whatever
# it holds: a string or a number there is emptied. A *weak* name is one a
# secret is often kept under and an ordinary value as often
# (``signature``: a key or "Best regards"); the value goes only when it has
# the shape of a credential itself (:func:`_secret_shaped`). A whole word
# of the name counts, joined words too (``api_key`` holds ``apikey``); a
# name ending in a word that only says where a secret is (``token_url``,
# ``key_file``, ``header_name``) is not a secret's name.
_STRONG_WORDS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "pw",
        "secret",
        "token",
        "apikey",
        "accesskey",
        "secretkey",
        "privatekey",
        "authtoken",
        "accesstoken",
        "authorization",
        "cookie",
        "passphrase",
        "credential",
        "credentials",
        "bearer",
    }
)
_WEAK_WORDS = (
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
    "passphrase",
    "credential",
)
# Names that end in a word that elsewhere only says where a secret is
# (``…_url``), and that hold one as often: weak.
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
_NAME_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")

STRONG = "strong"
WEAK = "weak"


def _name_tier(name: str | None) -> str | None:
    """``"strong"``, ``"weak"`` or ``None``: how far the name *name* says its value is a secret."""
    if not name:
        return None
    if names_a_secret(name, _WEAK_WORDS):
        words = [w.lower() for w in _NAME_WORDS.findall(name)]
        joined = [a + b for a, b in pairwise(words)]
        if any(w in _STRONG_WORDS for w in (*words, *joined)):
            return STRONG
        return WEAK
    if re.sub(r"[^a-z0-9]", "", name.lower()) in _SECRET_WHOLE_NAMES:
        return WEAK
    return None


def _names_secret(name: str) -> bool:
    """Whether a field called *name* is a secret's name, strong or weak."""
    return _name_tier(name) is not None


# The pairs a list of name/value entries (headers, form fields, variables)
# is written as: the keys an entry is named by, and those that hold what
# the entry or a schema property is set to.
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
# ``Password=…`` inside a connection string, and ``user:pass@host`` written
# without a scheme (``mailto:`` aside, which is an address).
_CONNECTION_PASSWORD = re.compile(r"(?i)(?<![A-Za-z])(?:password|pwd)\s*=\s*[^;\s]")
_DSN_USER_INFO = re.compile(r"^[^\s:@/=]+:[^\s@/]+@\S")
# Path words after which the rest of a URL is the secret of a webhook.
_WEBHOOK_SEGMENTS = frozenset({"webhook", "webhooks", "hook", "hooks"})
_WEBHOOK_TOKEN = re.compile(r"[A-Za-z0-9_\-]{12,}")

# What looks like a key without being recognised as one.
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_DATA_URI = re.compile(r"data:[\w.+\-/]+;base64,[A-Za-z0-9+/=]+")
_OPAQUE_RUN = re.compile(r"(?<![A-Za-z0-9_\-+=])[A-Za-z0-9_\-+=]{32,}")
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/_\-.])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/_\-])")
_WORD_LIKE = re.compile(r"[A-Z]?[a-z]+(?:[A-Z][a-z]+)*[0-9]*|[0-9]+")


def _plain(text: str, filler: str = "v") -> str:
    """*text* with every ``{{variable}}`` reduced to *filler*: what is literally written."""
    return _TEMPLATE.sub(filler, text)


def _mixed(text: str) -> bool:
    """Letters and digits mixed in one run of eight or more (a digest, a key, an id)."""
    return any(
        len(run) >= 8 and re.search(r"[A-Za-z]", run) and re.search(r"[0-9]", run)
        for run in re.split(r"[-_.+=/]", text)
    )


def _is_base64_key(text: str) -> bool:
    """A base64 run with ``/`` or ``+`` that reads as a key and not as a path."""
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


def _suspicious(text: str | None) -> bool:
    """Whether *text* holds a long opaque value that is not recognised as a secret.

    Thirty-two or more characters of an id or key alphabet with letters and
    digits mixed, or a base64 key (``…/…+…``). A UUID and a ``data:`` URI
    (an inline image) are not counted. Such a value travels; the export
    lists where it is under ``review``.
    """
    if not text or len(text) < 32:
        return False
    rest = _UUID.sub(" ", _DATA_URI.sub(" ", _plain(text, " ")))
    if any(_mixed(m.group(0)) for m in _OPAQUE_RUN.finditer(rest)):
        return True
    return _is_base64_key(rest)


def _secret_shaped(text: str | None) -> bool:
    """Whether *text* is a credential by its shape.

    A known token prefix or a JWT (:func:`has_token_shape`), a PEM private
    key, ``Basic`` / ``Bearer`` with a credential after it, a connection
    string with a password, ``user:pass@host``, or a URL that carries a
    credential (:func:`_url_has_secret`). A UUID, a hex id, any other long
    opaque value and an inline image are not: see :func:`_suspicious`.
    """
    if not text:
        return False
    if "://" in text:
        if any(
            _url_has_secret(m.group(0).rstrip(_URL_TRAILING)) for m in _URL_IN_TEXT.finditer(text)
        ):
            return True
        text = _URL_IN_TEXT.sub(" ", text)
    stripped = text.strip()
    if (
        has_token_shape(text)
        or _PEM_PRIVATE.search(text)
        or _CONNECTION_PASSWORD.search(text)
        or (_DSN_USER_INFO.match(stripped) and not stripped.lower().startswith("mailto:"))
    ):
        return True
    return any(_NOT_A_WORD.search(m.group(1)) for m in _SCHEME_CREDENTIAL.finditer(text))


def _webhook_marker(host: str, segments: list[str]) -> int | None:
    """The index of the path segment after which a webhook's secret starts, or ``None``.

    On a host named ``hooks.…`` everything after the first segment
    (``hooks.slack.com/services/T…/B…/…``); on any host, what follows a
    ``webhook(s)`` / ``hook(s)`` segment when the last segment is twelve or
    more token characters with letters and digits mixed
    (``…/api/webhooks/<id>/<token>``, ``…/bot/v2/hook/<uuid>``), not a
    word (``/webhooks/subscriptions``).
    """
    if host.startswith("hooks.") and len(segments) > 2 and any(segments[2:]):
        return 1
    for index, segment in enumerate(segments):
        if segment.lower() in _WEBHOOK_SEGMENTS:
            last = next((s for s in reversed(segments[index + 1 :]) if s), "")
            literal = _plain(unquote(last))
            if _WEBHOOK_TOKEN.fullmatch(literal) and (
                _UUID.fullmatch(literal)
                or (re.search(r"[A-Za-z]", literal) and re.search(r"[0-9]", literal))
            ):
                return index
            return None
    return None


def _webhook_cut(url: str) -> str | None:
    """*url* without the part of its path that is a webhook's secret, or ``None``."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return None
    segments = parts.path.split("/")
    marker = _webhook_marker(host, segments)
    if marker is None:
        return None
    return f"{parts.scheme}://{host}{port}{'/'.join(segments[: marker + 1])}/***"


def _query_value_is_secret(name: str, value: str) -> bool:
    """Whether the query parameter ``name=value`` carries a credential."""
    literal = _plain(unquote(value)).strip()
    if not value or _TEMPLATE.fullmatch(unquote(value).strip()):
        return False
    return _name_tier(unquote(name)) is not None or _secret_shaped(literal)


def _cut_url(url: str) -> tuple[str, bool]:
    """*url* without the credential it carries, and whether it carried one.

    User-info goes; a webhook's secret path goes (:func:`_webhook_cut`); a
    query parameter named after a secret or holding a credential goes, the
    others stay; a path segment with a known token shape is written
    ``***``; a fragment shaped like a credential goes. A ``{{variable}}``
    anywhere is kept as written. A UUID or an id in the path is not a
    credential and stays.
    """
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return strip_url_secrets(url) or "", True
    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
        changed = True
    segments = parts.path.split("/")
    marker = _webhook_marker((parts.hostname or "").lower(), segments)
    if marker is not None:
        segments = [*segments[: marker + 1], "***"]
        changed = True
    else:
        for index, segment in enumerate(segments):
            if segment and has_token_shape(_plain(unquote(segment))):
                segments[index] = "***"
                changed = True
    kept: list[str] = []
    for piece in parts.query.split("&") if parts.query else []:
        name, _, value = piece.partition("=")
        if _query_value_is_secret(name, value):
            changed = True
            continue
        kept.append(piece)
    fragment = parts.fragment
    if fragment and _secret_shaped(_plain(unquote(fragment))):
        fragment = ""
        changed = True
    if not changed:
        return url, False
    return urlunsplit((parts.scheme, netloc, "/".join(segments), "&".join(kept), fragment)), True


def _url_has_secret(url: str) -> bool:
    """Whether *url* carries a credential (:func:`_cut_url`)."""
    return _cut_url(url)[1]


def _cut_urls(text: str) -> tuple[str, bool]:
    """*text* with every URL that carries a credential cut back (:func:`_cut_url`)."""
    changed = False
    if "://" not in text:
        return text, False

    def bare(match: re.Match[str]) -> str:
        nonlocal changed
        url = match.group(0)
        # Closing punctuation after the URL belongs to the sentence.
        core = url.rstrip(_URL_TRAILING)
        cut, hit = _cut_url(core)
        if not hit:
            return url
        changed = True
        return cut + url[len(core) :]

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


def _prose(text: str | None, found: _Found, path: str) -> str | None:
    """:func:`_redact` for one field of an asset, recording what it did at *path*."""
    redacted, hit = _redact(text)
    if hit:
        found.add_cut(path)
    elif _suspicious(redacted):
        found.add_review(path)
    return redacted


def _holds_secret(text: str | None) -> bool:
    """Whether :func:`_redact` would change *text*: for text that travels as written."""
    return _redact(text)[1]


def _clean_text(key: str | None, text: str) -> tuple[str, bool]:
    """*text* without the secret it holds; whether it held one.

    A string that is one ``{{variable}}`` is a reference and stays; a
    literal written next to a variable is judged like any other. Text
    under a prose key (:data:`_PROSE_KEYS`) keeps everything but the
    secret (:func:`_redact`). Under a strong secret name a string is
    emptied; under a weak one, or a neutral one, it is emptied when it is
    shaped like a credential, and a URL in it that carries one is cut back.
    """
    if not text or _TEMPLATE.fullmatch(text.strip()):
        return text, False
    if key is not None and key.lower() in _PROSE_KEYS:
        redacted, hit = _redact(text)
        return redacted or "", hit
    if _name_tier(key) == STRONG:
        return "", True
    cleaned, changed = _cut_urls(text)
    if _redact_tokens(cleaned)[1]:
        return "", True
    return cleaned, changed


def _scrub(
    value: Any, found: _Found | None = None, path: str = ""
) -> tuple[Any, bool]:
    """*value* (JSON) with the secrets in it removed; whether any was.

    Each string goes through :func:`_clean_text` under the key that names
    it, and a number under a strong secret name becomes ``null``
    (``true`` / ``false`` switch something and stay; a number under a weak
    name, ``pin`` or ``sig_figs``, stays). Three shapes name a value from
    somewhere else than its own key: the ``value`` of a pair
    (``{"key": "Authorization", "value": …}``, ``{"header": …, "val":
    …}``), the default of a variable (``{"name": "api_key",
    "default_value": …}``) and the default, examples and allowed values of
    a schema property (``{"api_key": {"default": …}}``). The field that
    holds an entry's name (``key`` / ``name`` / ``header``) is a name,
    never a secret by being called ``key``.

    With *found*, every path cut and every value left that looks like a
    key (:func:`_suspicious`) is recorded under *path*.
    """
    record = found if found is not None else _Found()
    before = len(record.cut)

    def walk(node: Any, key: str | None, where: str) -> Any:
        if isinstance(node, str):
            cleaned, hit = _clean_text(key, node)
            if hit:
                record.add_cut(where)
            elif _suspicious(cleaned):
                record.add_review(where)
            return cleaned
        if isinstance(node, dict):
            pair_name = next(
                (node[k] for k in _PAIR_NAME_KEYS if isinstance(node.get(k), str)), None
            )
            # What the values of this object are named by: the entry's own
            # name, or the secret-named key the object sits under.
            named_by = (
                pair_name
                if pair_name is not None and _name_tier(pair_name) is not None
                else key
                if _name_tier(key) is not None
                else None
            )
            out: dict[Any, Any] = {}
            for k, v in node.items():
                under = k if isinstance(k, str) else None
                if k in _PAIR_NAME_KEYS:
                    under = None
                elif k in _VALUE_KEYS and named_by is not None:
                    under = named_by
                out[k] = walk(v, under, _at(where, k))
            return out
        if isinstance(node, list):
            return [walk(v, key, f"{where}[{i}]") for i, v in enumerate(node)]
        if (
            isinstance(node, (int, float))
            and not isinstance(node, bool)
            and _name_tier(key) == STRONG
        ):
            record.add_cut(where)
            return None
        return node

    cleaned = walk(value, None, path)
    return cleaned, len(record.cut) > before


def _clean_base_url(url: str | None) -> tuple[str | None, bool]:
    if not url:
        return url, False
    cut, hit = _cut_url(url)
    return (cut or None, True) if hit else (url, False)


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


_OAUTH_KEYS = (
    "authorization_endpoint",
    "token_endpoint",
    "revocation_endpoint",
    "issuer",
    "scope",
    "token_endpoint_auth_method",
)


def _carried_oauth(value: Any) -> dict[str, str] | None:
    """What of an ``oauth_config`` travels: the endpoints and the scope.

    The client id and secret stay behind, and so does everything of a client
    that was registered automatically: the importing instance registers its own.
    """
    cfg = OAuthClientConfig.from_stored(value)
    if cfg.registered:
        return {"scope": cfg.scope} if cfg.scope else None
    kept: dict[str, str] = {}
    for key in _OAUTH_KEYS:
        item = getattr(cfg, key)
        if not item or (key == "issuer" and cfg.issuer_defaulted):
            continue
        cleaned, hit = _clean_base_url(item) if key.endswith("endpoint") else (item, False)
        if cleaned and not hit:
            kept[key] = cleaned
    return kept or None


def _imported_oauth(auth_type: str | None, value: Any, where: str) -> dict[str, Any] | None:
    """The ``oauth_config`` to store for one that came in a bundle."""
    if auth_type != "oauth2":
        return None
    try:
        return OAuthClientConfig.from_owner_input(_carried_oauth(value)).to_stored() or None
    except ValueError as exc:
        raise _invalid(f"{where}.oauth_config: {exc}") from None


def _clean_path(path: str) -> tuple[str, bool]:
    """An action's request path without the credential it carries (:func:`_cut_url`)."""
    if not path:
        return path, False
    prefix = "https://host"
    cut, hit = _cut_url(prefix + ("" if path.startswith("/") else "/") + path)
    if not hit:
        return path, False
    rest = cut[len(prefix) :]
    return (rest if path.startswith("/") else rest.lstrip("/")), True


def _clean_action(
    action: dict[str, Any], found: _Found | None = None, path: str = ""
) -> tuple[dict[str, Any], bool]:
    """A connector action without the secrets in its path, description, schema and body."""
    record = found if found is not None else _Found()
    before = len(record.cut)
    action_path, path_cut = _clean_path(str(action.get("path") or ""))
    if path_cut:
        record.add_cut(_at(path, "path"))
    elif _suspicious(action_path):
        record.add_review(_at(path, "path"))
    description = _prose(action.get("description"), record, _at(path, "description"))
    schema, _ = _scrub(action.get("parameters_schema"), record, _at(path, "parameters_schema"))
    template, _ = _scrub(
        action.get("request_body_template"), record, _at(path, "request_body_template")
    )
    cleaned = {
        **action,
        "path": action_path,
        "description": description,
        "parameters_schema": schema,
        "request_body_template": template,
    }
    return cleaned, len(record.cut) > before


def _args_carry_secret(args: list[str]) -> bool:
    """Whether launch arguments carry a secret, by the address rule or this module's."""
    if launch_args_carry_secret(args):
        return True
    for index, arg in enumerate(args):
        # A launch line is read strictly: a base64 key there is taken for one.
        if _secret_shaped(arg) or _is_base64_key(arg):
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


# The fields of a step that name an asset of the file, ``action_id`` included.
_STEP_REF_FIELDS = (*_STEP_ID_FIELDS, "action_id")


def _clean_blueprint(
    blueprint: Any,
    is_ref: Callable[[str], bool],
    found: _Found | None = None,
    path: str = "blueprint",
) -> tuple[Any, bool]:
    """A blueprint without secrets, ids of other assets and named people.

    A step field that names an asset (:data:`_STEP_REF_FIELDS`) keeps only
    a reference of the file (*is_ref*); anything else there names
    something that does not travel, or an id of the source instance, and
    is emptied. A Human Intervention step's assignee written out (a user
    id, a name, an email) is a person of the source and is emptied too; a
    ``{{variable}}`` stays. The rest goes through :func:`_scrub`.
    """
    record = found if found is not None else _Found()
    before = len(record.cut)
    if isinstance(blueprint, dict) and isinstance(blueprint.get("nodes"), list):
        # A step is named by its id in what is recorded, not by its position.
        cleaned = {
            key: (
                [
                    _scrub(
                        node,
                        record,
                        f"{path}.nodes[{node.get('id', index) if isinstance(node, dict) else index}]",
                    )[0]
                    for index, node in enumerate(value)
                ]
                if key == "nodes"
                else _scrub(value, record, _at(path, key))[0]
            )
            for key, value in blueprint.items()
        }
    else:
        cleaned, _ = _scrub(copy.deepcopy(blueprint), record, path)
    nodes = cleaned.get("nodes") if isinstance(cleaned, dict) else None
    for index, node in enumerate(nodes if isinstance(nodes, list) else []):
        data = node.get("data") if isinstance(node, dict) else None
        if not isinstance(data, dict):
            continue
        where = f"{path}.nodes[{node.get('id', index)}].data"
        for field_name in _STEP_REF_FIELDS:
            value = data.get(field_name)
            if isinstance(value, list):
                kept = [v for v in value if isinstance(v, str) and is_ref(v)]
                if len(kept) != len([v for v in value if v]):
                    record.add_cut(_at(where, field_name))
                data[field_name] = kept
            elif isinstance(value, str) and value.strip() and not is_ref(value):
                data[field_name] = ""
                record.add_cut(_at(where, field_name))
        assignee = data.get("assignee")
        if isinstance(assignee, str) and assignee.strip() and "{{" not in assignee:
            data["assignee"] = ""
            record.add_cut(_at(where, "assignee"))
    return cleaned, len(record.cut) > before


def _carried_modes(model_config: Any) -> dict[str, str]:
    """The tool-mode settings of *model_config* that hold a value the runtime reads."""
    if not isinstance(model_config, dict):
        return {}
    return {
        key: model_config[key]
        for key, values in _AGENT_MODES.items()
        if isinstance(model_config.get(key), str) and model_config[key] in values
    }


def _carried_model_settings(model_config: Any) -> dict[str, Any]:
    """The model settings that travel: tool modes and the sampling, length,
    iteration and reasoning parameters (``core/agent/tuning.py``), each only
    when it holds a value the runtime reads. No model, endpoint or key."""
    from fim_one.core.agent.tuning import read_tuning

    carried: dict[str, Any] = dict(_carried_modes(model_config))
    for key, value in asdict(read_tuning(model_config)).items():
        if value is not None:
            carried[key] = value
    return carried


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


def _connector_part(connector: Connector, ref: str, found: _Found) -> dict[str, Any]:
    needs: list[str] = []
    if connector.auth_type and connector.auth_type != "none":
        needs.append("credentials")
    if connector.type == "database":
        needs.append("db_config")

    base_url, hit = _clean_base_url(connector.base_url)
    if hit:
        needs.append("base_url")
        found.add_cut("base_url")
    elif _suspicious(base_url):
        found.add_review("base_url")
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
            },
            found,
            f"actions[{action.name}]",
        )
        actions_scrubbed = actions_scrubbed or hit
        action_parts.append(part)
    if actions_scrubbed:
        needs.append("actions")

    return {
        "ref": ref,
        "name": connector.name,
        "description": _prose(connector.description, found, "description"),
        "icon": connector.icon,
        "connector_type": connector.type,
        "base_url": base_url,
        "auth_type": connector.auth_type,
        "auth_config": auth_config or None,
        "oauth_config": (
            _carried_oauth(connector.oauth_config) if connector.auth_type == "oauth2" else None
        ),
        "actions": action_parts,
        "needs_configuration": needs,
        "cut": found.cut,
    }


def _mcp_part(server: MCPServer, ref: str, found: _Found) -> dict[str, Any]:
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
    oauth = server.auth_type == "oauth2"
    if oauth:
        needs.append("credentials")
    # What a transport does not use is not written: a URL server's stale
    # command line, a stdio server's stale URL.
    url, args, command, cut = _clean_mcp_address(
        None if stdio else server.url,
        [str(a) for a in server.args] if stdio and isinstance(server.args, list) else None,
        server.command if stdio else None,
    )
    needs.extend(cut)
    for name in cut:
        found.add_cut(name)
    if server.working_dir:
        # A path of the source machine: not written, and said to be missing.
        needs.append("working_dir")
    return {
        "ref": ref,
        "name": server.name,
        "description": _prose(server.description, found, "description"),
        "transport": server.transport,
        "command": command,
        "args": args,
        "url": url,
        "env_keys": env_keys,
        "header_keys": header_keys,
        "auth_type": "oauth2" if oauth else "none",
        "oauth_config": _carried_oauth(server.oauth_config) if oauth else None,
        "needs_configuration": needs,
        "cut": found.cut,
    }


# Where an id of the source instance can still be written once the
# references are in: the free-form fields of each kind of part.
_ID_FIELDS: dict[str, tuple[str, ...]] = {
    "agent": ("description", "compact_instructions", "suggested_prompts", "grounding_config"),
    "skills": ("description", "resource_refs"),
    "workflows": ("description", "blueprint", "input_schema", "output_schema"),
    "connectors": ("description", "base_url", "actions"),
    "mcp_servers": ("description", "url", "args"),
    "knowledge_bases": ("description",),
}
_ID_CANDIDATE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)
_ID_TABLES: tuple[Any, ...] = (
    Agent,
    Connector,
    ConnectorAction,
    MCPServer,
    KnowledgeBase,
    Workflow,
    Skill,
    User,
)


def _label(where: str, index: int, item: Any) -> Any:
    """A workflow step by its id in a recorded path, anything else in a list by position."""
    if where.endswith("nodes") and isinstance(item, dict) and isinstance(item.get("id"), str):
        return item["id"]
    return index


def _canonical_id(text: str) -> str:
    raw = text.replace("-", "").lower()
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


async def _drop_instance_ids(db: AsyncSession, bundle: dict[str, Any]) -> None:
    """Take out of *bundle* every id of a row of this instance, in any spelling.

    A UUID is not a secret and is otherwise kept (an account or a record id
    of an external system); one that is the id of an agent, connector,
    action, MCP server, knowledge base, workflow, skill or user here names
    the source instance and does not travel. A string that is such an id
    is emptied; one that holds it has it replaced by :data:`REMOVED`.
    Each place is recorded under the part's ``cut``.
    """
    parts: list[dict[str, Any]] = [bundle["agent"]]
    kinds: list[str] = ["agent"]
    for kind in ("skills", "workflows", "connectors", "mcp_servers", "knowledge_bases"):
        parts.extend(bundle[kind])
        kinds.extend([kind] * len(bundle[kind]))

    def strings(node: Any) -> list[str]:
        if isinstance(node, str):
            return [node]
        if isinstance(node, dict):
            return [t for v in node.values() for t in strings(v)]
        if isinstance(node, list):
            return [t for v in node for t in strings(v)]
        return []

    candidates: set[str] = set()
    for kind, part in zip(kinds, parts, strict=True):
        for name in _ID_FIELDS[kind]:
            for text in strings(part.get(name)):
                candidates.update(_canonical_id(m.group(0)) for m in _ID_CANDIDATE.finditer(text))
    if not candidates:
        return
    local: set[str] = set()
    ordered = sorted(candidates)
    for model in _ID_TABLES:
        for start in range(0, len(ordered), 500):
            chunk = ordered[start : start + 500]
            rows = await db.execute(select(model.id).where(model.id.in_(chunk)))
            local.update(str(row) for row in rows.scalars())
    if not local:
        return

    def drop(node: Any, where: str, cut: list[str]) -> Any:
        if isinstance(node, str):
            matches = [
                m for m in _ID_CANDIDATE.finditer(node) if _canonical_id(m.group(0)) in local
            ]
            if not matches:
                return node
            if where not in cut:
                cut.append(where[:_MAX_PATH])
            if len(matches) == 1 and node.strip(" {}") == matches[0].group(0):
                return ""
            return _ID_CANDIDATE.sub(
                lambda m: REMOVED if _canonical_id(m.group(0)) in local else m.group(0), node
            )
        if isinstance(node, dict):
            return {k: drop(v, _at(where, k), cut) for k, v in node.items()}
        if isinstance(node, list):
            return [drop(v, f"{where}[{_label(where, i, v)}]", cut) for i, v in enumerate(node)]
        return node

    for kind, part in zip(kinds, parts, strict=True):
        for name in _ID_FIELDS[kind]:
            if name in part:
                part[name] = drop(part[name], name, part["cut"])


def _check_export_size(bundle: dict[str, Any]) -> None:
    """Refuse an agent too large for one file, saying which part does not fit."""

    def too_large(part: str, count: int, limit: int, name: str = "") -> AppError:
        what = f"connector {name!r} has {count} actions" if part == "actions" else (
            f"it holds {count} {part.replace('_', ' ')}"
        )
        return AppError(
            "bundle_export_too_large",
            status_code=422,
            detail=f"This agent is too large for one bundle: {what}; the limit is {limit}.",
            detail_args={"part": part, "name": name, "count": str(count), "limit": str(limit)},
        )

    for kind, limit in MAX_ITEMS.items():
        if len(bundle[kind]) > limit:
            raise too_large(kind, len(bundle[kind]), limit)
    for connector in bundle["connectors"]:
        if len(connector["actions"]) > MAX_ACTIONS_PER_CONNECTOR:
            raise too_large(
                "actions", len(connector["actions"]), MAX_ACTIONS_PER_CONNECTOR, connector["name"]
            )
    assets = 1 + sum(len(bundle[kind]) for kind in MAX_ITEMS)
    if assets > MAX_ASSETS:
        raise too_large("assets", assets, MAX_ASSETS)
    actions_count = sum(len(c["actions"]) for c in bundle["connectors"])
    if actions_count > MAX_ACTIONS:
        raise too_large("all_actions", actions_count, MAX_ACTIONS)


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

    # What a step of a workflow that travels may name: a reference of the file.
    travelling_refs = set(refs.values())

    model_config = agent.model_config_json if isinstance(agent.model_config_json, dict) else {}
    # What the agent had that is the source's own and does not travel.
    agent_needs: list[str] = []
    if any(k for k in model_config if k not in _AGENT_MODEL_KEYS and k != "notifications"):
        agent_needs.append("model")
    if agent.sandbox_config:
        agent_needs.append("sandbox")
    if agent.approval_channel_id or model_config.get("notifications"):
        agent_needs.append("channels")
    agent_found = _Found()
    grounding_config, grounding_cut = _scrub(
        agent.grounding_config, agent_found, "grounding_config"
    )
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
        "description": _prose(agent.description, agent_found, "description"),
        "instructions": agent.instructions,
        "execution_mode": agent.execution_mode,
        "model_config_json": _carried_model_settings(model_config) or None,
        "tool_categories": (
            [c for c in agent.tool_categories if c in _TOOL_CATEGORIES]
            if isinstance(agent.tool_categories, list)
            else None
        ),
        "suggested_prompts": (
            [
                _prose(prompt, agent_found, f"suggested_prompts[{index}]")
                for index, prompt in enumerate(agent.suggested_prompts)
                if isinstance(prompt, str)
            ]
            if isinstance(agent.suggested_prompts, list)
            else None
        ),
        "compact_instructions": _prose(
            agent.compact_instructions, agent_found, "compact_instructions"
        ),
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
        "cut": agent_found.cut,
    }
    found_by_part: list[tuple[str, str, _Found]] = [("agent", agent.name, agent_found)]

    skill_parts: list[dict[str, Any]] = []
    for skill_id in found.ids["skill"]:
        skill = skills.get(skill_id)
        if skill is None:
            continue
        skill_found = _Found()
        found_by_part.append(("skill", skill.name, skill_found))
        skill_refs: list[dict[str, Any]] = []
        for ref in skill.resource_refs or []:
            if not isinstance(ref, dict) or not isinstance(ref.get("type"), str):
                continue
            ref_id = ref.get("id")
            entry: dict[str, Any] = {"type": ref["type"]}
            alias = ref.get("alias")
            alias_path = f"resource_refs[{len(skill_refs)}].alias"
            if ref_id in refs:
                entry["ref"] = refs[ref_id]
                entry["name"] = ref.get("name")
                entry["alias"] = (
                    _prose(alias, skill_found, alias_path) if isinstance(alias, str) else None
                )
            elif ref_id in visible_names:
                # Not travelling, and the exporter can see it: by its name.
                entry["name"] = visible_names[ref_id]
                entry["alias"] = (
                    _prose(alias, skill_found, alias_path) if isinstance(alias, str) else None
                )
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
                "description": _prose(skill.description, skill_found, "description"),
                "content": skill.content,
                "script": skill.script,
                "script_type": skill.script_type,
                "resource_refs": skill_refs,
                "cut": skill_found.cut,
            }
        )

    workflow_parts: list[dict[str, Any]] = []
    for workflow_id in found.ids["workflow"]:
        workflow = workflows.get(workflow_id)
        if workflow is None:
            continue
        workflow_found = _Found()
        found_by_part.append(("workflow", workflow.name, workflow_found))
        blueprint, blueprint_scrubbed = _clean_blueprint(
            _replace_ids(workflow.blueprint or {}, refs),
            lambda value: value in travelling_refs,
            workflow_found,
        )
        input_schema, hit_input = _scrub(workflow.input_schema, workflow_found, "input_schema")
        output_schema, hit_output = _scrub(workflow.output_schema, workflow_found, "output_schema")
        env_keys = sorted(decrypt_workflow_env(workflow))
        workflow_needs = (["env"] if env_keys else []) + (
            ["steps"] if blueprint_scrubbed or hit_input or hit_output else []
        )
        workflow_parts.append(
            {
                "ref": refs[workflow.id],
                "name": workflow.name,
                "icon": workflow.icon,
                "description": _prose(workflow.description, workflow_found, "description"),
                "blueprint": blueprint,
                "input_schema": input_schema,
                "output_schema": output_schema,
                "env_keys": env_keys,
                "needs_configuration": workflow_needs,
                "cut": workflow_found.cut,
            }
        )

    connector_parts: list[dict[str, Any]] = []
    for i in found.ids["connector"]:
        if i in connectors:
            connector_found = _Found()
            found_by_part.append(("connector", connectors[i].name, connector_found))
            connector_parts.append(_connector_part(connectors[i], refs[i], connector_found))
    mcp_parts: list[dict[str, Any]] = []
    for i in found.ids["mcp_server"]:
        if i in servers:
            server_found = _Found()
            found_by_part.append(("mcp_server", servers[i].name, server_found))
            mcp_parts.append(_mcp_part(servers[i], refs[i], server_found))
    kb_parts: list[dict[str, Any]] = []
    for i in found.ids["knowledge_base"]:
        if i in kbs:
            kb_found = _Found()
            found_by_part.append(("knowledge_base", kbs[i].name, kb_found))
            kb_parts.append(
                {
                    "ref": refs[i],
                    "name": kbs[i].name,
                    "description": _prose(kbs[i].description, kb_found, "description"),
                    "chunk_strategy": kbs[i].chunk_strategy,
                    "chunk_size": kbs[i].chunk_size,
                    "chunk_overlap": kbs[i].chunk_overlap,
                    "retrieval_mode": kbs[i].retrieval_mode,
                    "cut": kb_found.cut,
                }
            )

    bundle = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "agent": agent_part,
        "skills": skill_parts,
        "workflows": workflow_parts,
        "connectors": connector_parts,
        "mcp_servers": mcp_parts,
        "knowledge_bases": kb_parts,
        "omitted": omitted,
        "review": review,
    }
    await _drop_instance_ids(db, bundle)
    # Values left as they are that look like a key: listed for the owner.
    for kind, name, part_found in found_by_part:
        review.extend({"type": kind, "name": name, "field": p} for p in part_found.review)
    _check_export_size(bundle)
    try:
        _parse(bundle)
    except AppError as exc:
        # Not the exporter's file to fix: say what of the agent does not fit.
        raise AppError(
            "bundle_export_invalid",
            status_code=422,
            detail=f"This agent cannot be written as a bundle: {exc.detail}",
            detail_args={"reason": str(exc.detail)},
        ) from None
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
    # The fields emptied or replaced, by the export or by this import: to fill again.
    cut: list[str] = field(default_factory=list)


@dataclass
class ImportWarning:
    """Something the importer should know, as a code and what it is about.

    ``skill_reference_missing`` (``skill``, ``type``, ``name``): a skill
    names an asset that is not in the file. ``workflow_reference_unresolved``
    (``workflow``, ``node``, ``type``): a step names an asset that could
    not be resolved. ``workflow_reference_not_enabled`` (the same): a step
    names an asset of the file that was imported switched off, until what
    it needs is configured.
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
        kind: str,
        action: str,
        audit_type: str,
        row: Any,
        original: str,
        needs: list[str],
        cut: tuple[list[str], _Found],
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
                cut=list(dict.fromkeys([*cut[0], *cut[1].cut])),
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
        kb_found = _Found()
        body = checked(
            KBCreate,
            f"knowledge base {kb.name!r}",
            name=names.free("knowledge_base", kb.name),
            description=_prose(kb.description, kb_found, "description"),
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
            (kb.cut, kb_found),
        )

    # -- connectors: no credential, whatever the file says -----------------------
    for conn in bundle.connectors:
        conn_found = _Found()
        body = checked(
            ConnectorImportRequest,
            f"connector {conn.name!r}",
            name=names.free("connector", conn.name),
            description=_prose(conn.description, conn_found, "description"),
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
        if base_url_cut:
            conn_found.add_cut("base_url")
        cleaned_actions = [
            _clean_action(a.model_dump(), conn_found, f"actions[{a.name}]") for a in body.actions
        ]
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
            oauth_config=_imported_oauth(
                body.auth_type, conn.oauth_config, f"connector {conn.name!r}"
            ),
            status="draft",
        )
        await add(
            "connector",
            actions.CONNECTOR_CREATE,
            "connector",
            connector,
            conn.name,
            needs,
            (conn.cut, conn_found),
        )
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
        srv_found = _Found()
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
            description=_prose(srv.description, srv_found, "description"),
            transport=srv.transport,
            command=clean_command,
            args=clean_args,
            url=clean_url,
            env=dict.fromkeys(env_keys, "") or None,
            headers=dict.fromkeys(header_keys, "") or None,
            auth_type=srv.auth_type,
        )
        _enforce_stdio_policy(body.transport, user)
        _validate_mcp_url(body.transport, body.url)
        if body.transport == "stdio":
            # The command as written is checked as the create endpoint
            # checks it, and the one stored too when cleaning shortened it:
            # a command line refused there is refused here.
            for command in dict.fromkeys(c for c in (srv.command, body.command) if c):
                try:
                    validate_stdio_command(command)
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
        if body.auth_type == "oauth2":
            needs.append("credentials")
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
                auth_type=body.auth_type,
                oauth_config=_imported_oauth(
                    body.auth_type, srv.oauth_config, f"MCP server {srv.name!r}"
                ),
                # Switched off until it is configured: an agent would only fail on it.
                is_active=not needs,
                allow_fallback=False,
            ),
            srv.name,
            needs,
            (srv.cut, srv_found),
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
    agent_found = _Found()
    grounding_config, grounding_cut = _scrub(
        bundle.agent.grounding_config, agent_found, "grounding_config"
    )
    agent_body = checked(
        AgentCreate,
        "agent",
        name=names.free("agent", bundle.agent.name),
        icon=bundle.agent.icon,
        description=_prose(bundle.agent.description, agent_found, "description"),
        instructions=bundle.agent.instructions,
        model_config_json=_carried_model_settings(model_config) or None,
        tool_categories=bundle.agent.tool_categories,
        suggested_prompts=(
            [
                _prose(prompt, agent_found, f"suggested_prompts[{index}]") or ""
                for index, prompt in enumerate(bundle.agent.suggested_prompts)
            ]
            if bundle.agent.suggested_prompts is not None
            else None
        ),
        kb_ids=kb_ids or None,
        connector_ids=connector_ids or None,
        mcp_server_ids=mcp_server_ids or None,
        grounding_config=grounding_config,
        execution_mode=bundle.agent.execution_mode,
        compact_instructions=_prose(
            bundle.agent.compact_instructions, agent_found, "compact_instructions"
        ),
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
        (bundle.agent.cut, agent_found),
    )

    # -- skills ---------------------------------------------------------------------
    for sk in bundle.skills:
        skill_found = _Found()
        stored_refs: list[dict[str, Any]] = []
        for ref_index, ref in enumerate(sk.resource_refs):
            entry: dict[str, Any] = {
                "type": ref.type,
                "name": ref.name,
                "alias": _prose(ref.alias, skill_found, f"resource_refs[{ref_index}].alias"),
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
            description=_prose(sk.description, skill_found, "description"),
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
            (sk.cut, skill_found),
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
        wf_found = _Found()
        clean_blueprint, blueprint_cut = _clean_blueprint(
            wf.blueprint, lambda value: value in new_ids, wf_found
        )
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
        imported_ids = set(new_ids.values())
        warnings.extend(
            ImportWarning(
                # An asset of this file that is switched off until configured
                # (an MCP server with values to fill in) is not missing.
                "workflow_reference_not_enabled"
                if missing.referenced_id in imported_ids
                else "workflow_reference_unresolved",
                {"workflow": wf.name, "node": missing.node_id, "type": missing.resource_type},
            )
            for missing in resolution.unresolved
        )
        input_schema, hit_input = _scrub(wf.input_schema, wf_found, "input_schema")
        output_schema, hit_output = _scrub(wf.output_schema, wf_found, "output_schema")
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
            description=_prose(wf.description, wf_found, "description"),
            blueprint=blueprint,
            input_schema=input_schema,
            output_schema=output_schema,
            status="draft",
        )
        if wf.env_keys:
            workflow.env_vars_blob = encrypt_credential(dict.fromkeys(wf.env_keys, ""))
        await add(
            "workflow",
            actions.WORKFLOW_CREATE,
            "workflow",
            workflow,
            wf.name,
            needs,
            (wf.cut, wf_found),
        )

    await db.commit()
    return ImportResult(
        agent_id=agent.id,
        created=created,
        warnings=warnings,
        omitted=[o.model_dump() for o in bundle.omitted],
    )
