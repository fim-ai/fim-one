"""The conversation event log: one append-only list of events per conversation.

Every event has a sequence number (``seq``) that starts at 1 and rises by
one within its conversation, a type, the turn it belongs to, a time and a
JSON payload. The log is written beside the ``messages`` table, not in
place of it: :func:`project_history` rebuilds the message history from the
events alone, which is what makes the log usable for replay, for picking a
stream up after a disconnect and for tracing.

Four parts:

- :func:`append_events` is the only writer. It hands out sequence numbers
  so that two writers on one conversation never share one and a reader
  never sees a number below one it has already read.
- One queue per conversation in this process. Everything the application
  logs goes through it (:class:`TurnEventRecorder`, :func:`record_event`,
  :func:`record_event_soon`, :func:`record_after_commit`), so events are
  numbered in the order they were recorded, whoever recorded them. A
  background task writes the queue. Another process has its own queue:
  between processes the order is the order of the writes.
- :class:`TurnEventRecorder` is what a chat turn writes through. Recording
  is synchronous (the agent loop's callbacks are).
- :func:`project_history` turns events back into messages.

Outside messages a payload is stored without the secrets it carried
(:func:`redact_payload`). A payload is cut to :data:`MAX_PAYLOAD_BYTES`;
the row says so in ``truncated``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import re
import time
import uuid
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, Protocol

from fim_one.core.assembly.mcp_address import TOKEN_IN_TEXT
from fim_one.core.security.redact import MASK, is_secret_key
from fim_one.core.utils import cancel_requested, spawn_background

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------

TURN_STARTED = "turn.started"
TURN_ERROR = "turn.error"
TURN_BLOCKED = "turn.blocked"
TURN_ENDED = "turn.ended"
MESSAGE_USER = "message.user"
MESSAGE_ASSISTANT = "message.assistant"
MESSAGE_TOOL = "message.tool"
MODEL_STARTED = "model.started"
MODEL_FINISHED = "model.finished"
TOOL_STARTED = "tool.started"
TOOL_FINISHED = "tool.finished"
# What a running call said about itself (a message, a fraction done).
TOOL_PROGRESS = "tool.progress"
# Most ``tool.progress`` events one turn writes to the log; later ones are
# still streamed, not logged.
MAX_PROGRESS_EVENTS_PER_TURN = 500
STEP_STARTED = "step.started"
STEP_FINISHED = "step.finished"
STEP_VERIFICATION = "step.verification"
PHASE_CHANGED = "phase.changed"
CONFIRMATION_REQUESTED = "confirmation.requested"
CONFIRMATION_RESOLVED = "confirmation.resolved"
QUESTION_ASKED = "question.asked"
QUESTION_ANSWERED = "question.answered"
CONTEXT_COMPACTED = "context.compacted"
INJECT_ABSORBED = "inject.absorbed"
INJECT_RECALLED = "inject.recalled"
SUGGESTIONS_GENERATED = "suggestions.generated"
OTHER = "other"

# Where a called tool comes from (``tool.*`` payload ``tool_source``): part
# of the platform, an MCP server, a connector, or not one of the turn's
# tools at all (a name the model made up). Events without the field were
# written before it existed.
TOOL_BUILTIN = "builtin"
TOOL_MCP = "mcp"
TOOL_CONNECTOR = "connector"
TOOL_UNREGISTERED = "unregistered"


def tool_source(tool: object | None) -> str:
    """Where *tool* (a registered tool object, or ``None``) comes from."""
    if tool is None:
        return TOOL_UNREGISTERED
    module = type(tool).__module__
    if module.startswith("fim_one.core.mcp"):
        return TOOL_MCP
    if module.startswith("fim_one.core.tool.connector"):
        return TOOL_CONNECTOR
    if module.startswith("fim_one."):
        return TOOL_BUILTIN
    # Not a class of the platform's: named by whoever wrote it.
    return TOOL_UNREGISTERED


# How a turn ended (``turn.ended`` payload ``reason``).
REASON_COMPLETED = "completed"
REASON_FAILED = "failed"
REASON_BLOCKED = "blocked"
REASON_INTERRUPTED = "interrupted"
# Stopped by its user (the stop endpoint), not by a client going away.
REASON_CANCELLED = "cancelled"

# ---------------------------------------------------------------------------
# Payload size
# ---------------------------------------------------------------------------

# Hard cap on one event's payload, as serialized JSON.
MAX_PAYLOAD_BYTES = 256 * 1024
# Longest string kept in a payload that is not a message (tool arguments,
# tool output, reasoning, error text). File contents a tool read or wrote
# stay out of the log beyond this preview.
MAX_FIELD_CHARS = 8_000

# Keys of an assistant message's metadata that are not copied into its
# event: the turn's stream events (the log has them as events of their
# own) and the answer (it is the message content).
MESSAGE_METADATA_OMITTED = frozenset({"sse_events", "answer"})

_CUT_MARK = "…[truncated]"


def _size(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _clip_strings(value: Any) -> tuple[Any, bool]:
    """Cut every string in *value* to :data:`MAX_FIELD_CHARS`."""
    if isinstance(value, str):
        if len(value) > MAX_FIELD_CHARS:
            return value[:MAX_FIELD_CHARS] + _CUT_MARK, True
        return value, False
    if isinstance(value, list):
        cut = False
        items = []
        for item in value:
            clipped, was_cut = _clip_strings(item)
            items.append(clipped)
            cut = cut or was_cut
        return items, cut
    if isinstance(value, dict):
        cut = False
        out: dict[str, Any] = {}
        for key, item in value.items():
            clipped, was_cut = _clip_strings(item)
            out[key] = clipped
            cut = cut or was_cut
        return out, cut
    return value, False


def _fit_content(payload: dict[str, Any]) -> dict[str, Any]:
    """Shorten ``payload["content"]`` until the payload fits the cap."""
    content = payload.get("content")
    if not isinstance(content, str):
        return payload
    low, high = 0, len(content)
    while low < high:
        mid = (low + high + 1) // 2
        if _size({**payload, "content": content[:mid] + _CUT_MARK}) <= MAX_PAYLOAD_BYTES:
            low = mid
        else:
            high = mid - 1
    return {**payload, "content": content[:low] + _CUT_MARK}


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

# Events stored as they were recorded: a message is the row of ``messages``
# and the suggestions are part of one (:func:`project_history`).
_VERBATIM_TYPES = frozenset({"suggestions.generated"})

# The words of a field's name: split on ``_``, ``-``, ``.``, white space and
# camelCase, as :func:`fim_one.core.security.redact.is_secret_key` splits them.
_NAME_WORDS = re.compile(r"[_\-.\s]+|(?<=[a-z0-9])(?=[A-Z])")
# A name can be a question ("What is the password?"): its punctuation is not
# part of its words.
_NAME_PUNCTUATION = re.compile(r"[^\w.\-]+")
# Languages written without spaces, or with endings on the word.
_SECRET_IN_OTHER_SCRIPTS = re.compile("密码|密碼|口令|密钥|密鑰|令牌|權杖|パスワード|トークン|비밀번호|암호|토큰")
# A name that ends in one of these says what kind of value it holds, not a
# secret: ``token_url``, ``authorization_url``, ``token_count``,
# ``api_key_id``, ``token_type``, ``key_name``.
_DESCRIBING_LAST_WORDS = frozenset(
    {
        "url",
        "uri",
        "endpoint",
        "count",
        "id",
        "ids",
        "type",
        "name",
        "file",
        "path",
        "size",
        "length",
        "limit",
        "ttl",
        "expiry",
        "expires",
    }
)
# A token named after paging (``next_page_token``, ``continuation_token``,
# ``pagination_token``, ``cursor_token``) is a position in a result list.
_PAGING_WORDS = frozenset({"page", "next", "continuation", "pagination", "cursor"})


def _names_a_secret(name: str) -> bool:
    """Whether a field called *name* holds a secret, as the event log reads names.

    :func:`is_secret_key`, except that a field called just ``key`` (an
    object key, a cache key), a name ending in a word of
    :data:`_DESCRIBING_LAST_WORDS` and a paging token are not secrets.
    ``api_key``, ``secret_key`` and ``access_key`` still are.
    """
    if _SECRET_IN_OTHER_SCRIPTS.search(name):
        return True
    name = _NAME_PUNCTUATION.sub(" ", name).strip()
    words = [word.lower() for word in _NAME_WORDS.split(name) if word]
    if not words or words == ["key"]:
        return False
    if words[-1] in _DESCRIBING_LAST_WORDS:
        return False
    if "token" in words and _PAGING_WORDS.intersection(words):
        return False
    if ("api", "key") in pairwise(words):
        return True
    return is_secret_key(name)


def _mask_named_fields(value: Any) -> Any:
    """A copy of *value* with the values of fields named like a secret masked.

    The walk of :func:`fim_one.core.security.redact.redact_secrets`, with
    the event log's reading of a name (:func:`_names_a_secret`). The caller
    has checked the nesting (:data:`_MAX_NESTING`).
    """
    if isinstance(value, dict):
        return {
            key: MASK
            if isinstance(key, str) and _names_a_secret(key) and item not in (None, "")
            else _mask_named_fields(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_named_fields(item) for item in value]
    return value


# A URL in running text: scheme://… up to white space.
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://\S+")
# A host with an optional port, as the authority of a URL is written.
_PLAIN_AUTHORITY = re.compile(r"[^:]*(:\d*)?|\[[^\]]*\](:\d*)?")
# ``//user:pass@`` without a scheme in front.
_STRAY_USER_INFO = re.compile(r"//[^/\s@]*@")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_LONG_SEGMENT = re.compile(r"[A-Za-z0-9_\-]{32,}")
# A credential by its shape wherever it stands: the known token prefixes of
# :data:`fim_one.core.assembly.mcp_address.TOKEN_IN_TEXT`, a JWT with its
# signature, and the value after ``Bearer``.
_TOKEN = re.compile(TOKEN_IN_TEXT.pattern + r"(?:\.[A-Za-z0-9_\-]+)*")
_BEARER_VALUE = re.compile(r"(?i)(?<![A-Za-z0-9_\-])(bearer\s+)[A-Za-z0-9._~+/=\-]{16,}")


def _opaque_segment(segment: str) -> bool:
    """A path segment of 32 or more characters mixing letters and digits, not a UUID."""
    if not _LONG_SEGMENT.fullmatch(segment) or _UUID.fullmatch(segment):
        return False
    return any(
        len(run) >= 8 and re.search(r"[A-Za-z]", run) and re.search(r"[0-9]", run)
        for run in re.split(r"[-_]", segment)
    )


def _mask_url(match: re.Match[str]) -> str:
    """A URL without its user-info and with opaque path segments masked.

    The query string and the fragment stay: the values in them named like a
    secret, or shaped like a token, are masked by the passes over the text
    that follow (:func:`_mask_named_values`, :data:`_TOKEN`).
    """
    url = match.group(0)
    scheme, _, rest = url.partition("://")
    slash_at = rest.find("/")
    authority_end = len(rest) if slash_at < 0 else slash_at
    candidate = rest[:authority_end]
    if "@" in candidate:
        before = candidate.rsplit("@", 1)[0]
        if not re.search(r"[?#]", before) or ":" in re.split(r"[?#]", before, maxsplit=1)[0]:
            rest = rest[len(before) + 1 :]
    cut = re.search(r"[?#]", rest)
    head, tail = (rest[: cut.start()], rest[cut.start() :]) if cut else (rest, "")
    authority, slash, path = head.partition("/")
    if "@" in path and not _PLAIN_AUTHORITY.fullmatch(authority):
        # ``user:p/ss@host/x``: a password with a slash in it.
        authority, slash, path = path.rsplit("@", 1)[1].partition("/")
    path = "/".join(MASK if _opaque_segment(segment) else segment for segment in path.split("/"))
    return f"{scheme}://{authority}{slash}{path}{tail}"


def _mask_urls(text: str) -> str:
    return _STRAY_USER_INFO.sub("//", _URL.sub(_mask_url, text))


def _mask_tokens(text: str) -> str:
    text = _TOKEN.sub(MASK, text)
    return _BEARER_VALUE.sub(lambda match: match.group(1) + MASK, text)


# ``name: value`` and ``name=value`` in running text (a header dump, a
# command line, the ``repr`` of a dict, JSON that was cut short, a query
# string). The name decides (:func:`_names_a_secret`); the value is what
# follows in quotes, or up to the next separator.
_NAMED_VALUE = re.compile(
    # A name starts where a word starts: tried at every character of a long
    # run of letters, the pattern costs the run's length times 64.
    r"""(?<![A-Za-z0-9_])(?P<name>[A-Za-z][A-Za-z0-9_.\-]{1,63})(?P<close>["']?)"""
    r"""(?P<sep>\s*[:=]\s*)"""
    r"""(?:(?P<quote>["'])(?P<quoted>[^"'\n]*)(?P=quote)|(?P<bare>[^\s"',;&})\]]+))"""
)
# Headers whose value runs to the end of the line (``Bearer <token>``,
# ``a=1; b=2``).
_LINE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
_REST_OF_LINE = re.compile(r"[^\n\r\"']*")
# ``token: Bearer <value>``: the scheme is not the secret, what follows is.
_AUTH_SCHEMES = frozenset({"bearer", "basic", "token"})
_SCHEME_VALUE = re.compile(r"[ \t]*[^\s\"',;&})\]]*")
# How much of a string is searched for URLs and named values: what is
# kept of it, and room for a secret that straddles the cut to end.
_SEARCHED_CHARS = MAX_FIELD_CHARS + 1_000
# How deep JSON carried inside a string is opened.
_MAX_NESTED_JSON = 4
# Deepest nesting of lists and dicts that is walked. JSON text nested deeper
# is kept as a string; a payload nested deeper is not stored.
_MAX_NESTING = 32


def _nesting(value: Any, limit: int) -> int:
    """How deep *value* nests lists and dicts, counted up to ``limit + 1``."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, level = stack.pop()
        if not isinstance(item, dict | list):
            continue
        deepest = max(deepest, level)
        if deepest > limit:
            return deepest
        children = item.values() if isinstance(item, dict) else item
        stack.extend((child, level + 1) for child in children)
    return deepest


def _end_of(pattern: re.Pattern[str], text: str, start: int) -> int:
    match = pattern.match(text, start)
    return match.end() if match is not None else start


def _mask_named_values(text: str) -> str:
    if ":" not in text and "=" not in text:
        return text
    out: list[str] = []
    copied = 0
    position = 0
    while (match := _NAMED_VALUE.search(text, position)) is not None:
        name = match.group("name")
        if not _names_a_secret(name):
            # The value may itself be ``name=value``: look again after the name.
            position = match.end("name")
            continue
        end = match.end()
        if match.group("quoted") is not None:
            quote = match.group("quote")
            masked = f"{quote}{MASK}{quote}"
        else:
            masked = MASK
            if name.lower() in _LINE_HEADERS and ":" in match.group("sep"):
                end = _end_of(_REST_OF_LINE, text, end)
            elif match.group("bare").lower() in _AUTH_SCHEMES:
                end = _end_of(_SCHEME_VALUE, text, end)
        out.append(text[copied : match.start()])
        out.append(f"{name}{match.group('close')}{match.group('sep')}{masked}")
        copied = position = end
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


class _Redaction:
    """One pass over a payload; ``cut`` says whether text was dropped on the way."""

    def __init__(self) -> None:
        self.cut = False

    def text(self, text: str, depth: int) -> str:
        if depth < _MAX_NESTED_JSON and text.lstrip()[:1] in ("{", "["):
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError):
                parsed = None
            # Nested too deep to walk: searched as the text it is.
            if isinstance(parsed, dict | list) and _nesting(parsed, _MAX_NESTING) <= _MAX_NESTING:
                cleaned = self.value(_mask_named_fields(parsed), depth + 1)
                # Unchanged: the text stays as it was written.
                return text if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
        # What is kept of a string is its first MAX_FIELD_CHARS characters,
        # so only that much is searched: the patterns are slow on megabytes
        # of text without white space (an encoded file).
        dropped = len(text) > _SEARCHED_CHARS
        if dropped:
            text = text[:_SEARCHED_CHARS]
            self.cut = True
        if "//" in text:
            text = _mask_urls(text)
        text = _mask_tokens(_mask_named_values(text))
        return text + _CUT_MARK if dropped else text

    def value(self, value: Any, depth: int) -> Any:
        if isinstance(value, str):
            return self.text(value, depth)
        if isinstance(value, list):
            return [self.value(item, depth) for item in value]
        if isinstance(value, dict):
            return {key: self.value(item, depth) for key, item in value.items()}
        return value


def _redact(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    if _nesting(payload, _MAX_NESTING) > _MAX_NESTING:
        raise ValueError(f"payload nests deeper than {_MAX_NESTING} levels")
    redaction = _Redaction()
    cleaned: dict[str, Any] = redaction.value(_mask_named_fields(payload), 0)
    return cleaned, redaction.cut


def redact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """A copy of *payload* without the secrets a tool call or an error carries.

    - The value of a field named like a secret (``api_key``, ``password``,
      ``Authorization``, ``set-cookie``, ``token``) becomes ``****``
      (:func:`_names_a_secret`: not a field called just ``key``, not a
      name ending in ``_url``, ``_count``, ``_id``, ``_type``, ``_name``
      and the like, not a paging token).
    - A URL in a string loses its user-info; a path segment of 32 or more
      characters mixing letters and digits becomes ``****`` (a UUID stays).
      The query string stays, with the values named like a secret masked.
    - A string that is JSON (a tool's output usually is) is opened and
      treated the same way; in other text, ``name: value`` and
      ``name=value`` lose the value when the name is a secret's.
    - A known token prefix (``sk-``, ``ghp_``, ``xoxb-``, ``AIza``, a JWT)
      and the value after ``Bearer`` are masked wherever they stand.

    A secret under a name that does not say so, or loose in a sentence, is
    not recognised. Text that is not JSON is searched, and kept, up to
    ``_SEARCHED_CHARS`` characters.
    """
    return _redact(payload)[0]


def _snapshot(payload: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """A copy of *payload* in plain JSON types, and its length as JSON text.

    The caller may go on changing its dict, and what is stored must be
    what was recorded.
    """
    text = json.dumps(dict(payload), ensure_ascii=False, default=str)
    data: dict[str, Any] = json.loads(text, parse_constant=str)
    if "\\u0000" in text or _LONE_SURROGATE.search(text):
        data = _storable(data)
    return data, len(text)


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _storable(value: Any) -> Any:
    """*value* with the characters PostgreSQL has no text for replaced by U+FFFD.

    It stores a NUL or half a surrogate pair in a ``json`` column, and then
    fails every query that reads any field of that row as text.
    """
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_storable(item) for item in value]
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    return value


# One answered question in what ``ask_user_question`` returns
# (``format_answers``), up to the next one or the closing sentence.
_ANSWERED = re.compile(
    r'"(?P<question>[^"]{1,2000})" = (?P<answer>".*?"(?: \(user note: .*?\))?)'
    r'(?=; "[^"]{1,2000}" = |\. You can now continue|$)',
    re.DOTALL,
)


def _mask_answers(data: dict[str, Any]) -> dict[str, Any]:
    """Mask the answers to questions that ask for a secret in a tool's result."""
    text = data.get("observation")
    if data.get("tool_name") != "ask_user_question" or not isinstance(text, str):
        return data

    def masked(match: re.Match[str]) -> str:
        question = match.group("question")
        return f'"{question}" = "{MASK}"' if _names_a_secret(question) else match.group(0)

    return {**data, "observation": _ANSWERED.sub(masked, text)}


def _finish_payload(event_type: str, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Redact and cut a payload that is already a plain copy."""
    truncated = False
    is_message = event_type.startswith("message.")
    if not is_message:
        if event_type not in _VERBATIM_TYPES:
            # Before the cut: half a URL or half a JSON document is not
            # recognised for what it is.
            data, truncated = _redact(_mask_answers(data))
        data, clipped = _clip_strings(data)
        truncated = truncated or clipped
    if _size(data) <= MAX_PAYLOAD_BYTES:
        return data, truncated
    if is_message:
        if data.get("metadata") is not None:
            data = {**data, "metadata": None}
        if _size(data) > MAX_PAYLOAD_BYTES:
            data = _fit_content(data)
        if _size(data) <= MAX_PAYLOAD_BYTES:
            return data, True
    return {"dropped": True, "keys": sorted(data)[:50]}, True


def clamp_payload(
    event_type: str, payload: Mapping[str, Any] | None
) -> tuple[dict[str, Any] | None, bool]:
    """Return *payload* as it is stored, and whether it was cut.

    A message keeps its text whole and unchanged up to the hard cap: over
    it, the metadata goes first, then the end of the content. Any other
    event goes through :func:`redact_payload`, then has each string cut to
    :data:`MAX_FIELD_CHARS`; if it is still over the cap, only the names
    of its fields are kept. Raises ``ValueError`` for an event other than a
    message nested deeper than ``_MAX_NESTING`` levels; where events are
    written, such an event keeps only the names of its fields.
    """
    if payload is None:
        return None, False
    data, _chars = _snapshot(payload)
    return _finish_payload(event_type, data)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EventDraft:
    """An event that has not been given its sequence number yet."""

    type: str
    payload: Mapping[str, Any] | None = None
    # The payload was already cut by :func:`clamp_payload`.
    truncated: bool = False
    # When it happened, if that is earlier than when it is written.
    at: datetime | None = None
    # The turn it belongs to; ``None`` takes the turn of the batch.
    turn_id: str | None = field(default=None, compare=False)
    # Set when the payload is already a plain copy the log owns
    # (:func:`_snapshot`): its length as JSON text.
    snapshot_chars: int | None = field(default=None, compare=False)


# A writer that loses the race for a number tries again with the next one;
# with N writers on one conversation the unluckiest needs N attempts.
# Writers of one process take turns (:data:`_APPEND_LOCKS`), so N is the
# number of processes writing to the conversation at that moment.
_MAX_APPEND_ATTEMPTS = 64

# One lock per conversation being written to in this process.
_APPEND_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

# A payload longer than this as JSON text is redacted and cut in a worker
# thread, off the event loop.
_PREPARE_INLINE_CHARS = 64_000


async def _stored_payload(draft: EventDraft) -> tuple[dict[str, Any] | None, bool]:
    """The payload of *draft* as it goes into its row, and whether it was cut."""
    if draft.payload is None:
        return None, False
    try:
        if draft.snapshot_chars is None:
            data, chars = _snapshot(draft.payload)
        else:
            data, chars = dict(draft.payload), draft.snapshot_chars
        if chars > _PREPARE_INLINE_CHARS:
            return await asyncio.to_thread(_finish_payload, draft.type, data)
        return _finish_payload(draft.type, data)
    except Exception:
        # The event is kept, without what could not be stored; the rest of
        # its batch does not depend on it.
        logger.warning(
            "Storing %s without its payload: it could not be prepared", draft.type, exc_info=True
        )
        return {"dropped": True, "keys": sorted(str(key) for key in draft.payload)[:50]}, True


async def append_events(
    conversation_id: str,
    drafts: Sequence[EventDraft],
    *,
    turn_id: str | None = None,
) -> list[int]:
    """Append *drafts* to the conversation's log, in order; return their numbers.

    Each row takes ``max(seq) + 1`` in the statement that inserts it, and
    the unique constraint on ``(conversation_id, seq)`` settles a tie: on
    PostgreSQL the second writer waits for the first to commit and then
    fails, on SQLite writers are serial anyway. The loser starts over, so
    numbers are handed out in commit order with no gaps and no repeats.
    The batch is one short transaction of its own.

    Raises ``LookupError`` when the conversation does not exist.
    """
    if not drafts:
        return []
    from sqlalchemy import func, insert, select
    from sqlalchemy.exc import IntegrityError

    from fim_one.db import create_session
    from fim_one.db.models import Conversation, ConversationEvent

    next_seq = (
        select(func.coalesce(func.max(ConversationEvent.seq), 0) + 1)
        .where(ConversationEvent.conversation_id == conversation_id)
        .scalar_subquery()
    )
    now = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    for draft in drafts:
        payload, truncated = await _stored_payload(draft)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "conversation_id": conversation_id,
                "type": draft.type,
                "turn_id": draft.turn_id if draft.turn_id is not None else turn_id,
                "payload": payload,
                "truncated": truncated or draft.truncated,
                # Set here, not by the database: SQLite's clock has whole
                # seconds, too coarse to time a tool call by.
                "created_at": draft.at or now,
            }
        )
    ids = [row["id"] for row in rows]

    lock = _APPEND_LOCKS.get(conversation_id)
    if lock is None:
        lock = _APPEND_LOCKS[conversation_id] = asyncio.Lock()
    async with lock:
        for attempt in range(_MAX_APPEND_ATTEMPTS):
            async with create_session() as db:
                try:
                    for row in rows:
                        await db.execute(insert(ConversationEvent).values(seq=next_seq, **row))
                    found = (
                        await db.execute(
                            select(ConversationEvent.id, ConversationEvent.seq).where(
                                ConversationEvent.id.in_(ids)
                            )
                        )
                    ).all()
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    exists = (
                        await db.execute(
                            select(Conversation.id).where(Conversation.id == conversation_id)
                        )
                    ).scalar_one_or_none()
                    if exists is None:
                        raise LookupError(
                            f"conversation {conversation_id} does not exist"
                        ) from None
                else:
                    seq_of = {str(row_id): int(seq) for row_id, seq in found}
                    return [seq_of[row_id] for row_id in ids]
            # Lost the number to another writer: let it finish, then retry.
            await asyncio.sleep(random.uniform(0, 0.005 * min(attempt + 1, 8)))
    raise RuntimeError(
        f"could not append to the event log of conversation {conversation_id} "
        f"after {_MAX_APPEND_ATTEMPTS} attempts"
    )


# ---------------------------------------------------------------------------
# The queue of a conversation
# ---------------------------------------------------------------------------

# The turn whose task is running, for events recorded from inside it by
# something other than its recorder (a confirmation being requested).
_CURRENT_TURN: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "conversation_events_turn", default=None
)

# Longest a writer outside a turn waits for its own event to be written.
DIRECT_WRITE_WAIT_SECONDS = 5.0


class _Queue:
    """What this process has recorded for one conversation and not written yet."""

    def __init__(self) -> None:
        self.pending: list[EventDraft] = []
        self.task: asyncio.Task[Any] | None = None


_QUEUES: dict[str, _Queue] = {}


def _enqueue(conversation_id: str, drafts: Sequence[EventDraft]) -> None:
    """Queue *drafts* behind everything already recorded for the conversation.

    Synchronous: the place in the queue is taken when the event is
    recorded, not when a task gets to run. Raises ``RuntimeError`` when
    there is no event loop to write on.
    """
    loop = asyncio.get_running_loop()
    queue = _QUEUES.get(conversation_id)
    if queue is None:
        queue = _QUEUES[conversation_id] = _Queue()
    queue.pending.extend(drafts)
    task = queue.task
    if task is None or task.done() or task.get_loop() is not loop:
        queue.task = spawn_background(_drain(conversation_id, queue), name="conversation-events")


async def _drain(conversation_id: str, queue: _Queue) -> None:
    """Write the queue, oldest first, one batch at a time, until it is empty."""
    try:
        while queue.pending:
            batch, queue.pending = queue.pending, []
            try:
                await append_events(conversation_id, batch)
            except LookupError:
                logger.info(
                    "Conversation %s is gone; dropping %d event(s)", conversation_id, len(batch)
                )
            except Exception:
                logger.warning(
                    "Failed to write %d event(s) of conversation %s",
                    len(batch),
                    conversation_id,
                    exc_info=True,
                )
                if cancel_requested():
                    # The process is stopping: a cancellation can come out
                    # of the database driver as an ordinary error.
                    return
                if len(batch) > 1 and not await _append_one_by_one(conversation_id, batch):
                    return
    finally:
        # Whatever is left when the task is stopped goes with the process.
        if _QUEUES.get(conversation_id) is queue and queue.task is asyncio.current_task():
            del _QUEUES[conversation_id]


async def _append_one_by_one(conversation_id: str, batch: Sequence[EventDraft]) -> bool:
    """Write a batch that failed as a whole, one event at a time.

    One event that cannot be written does not take the rest of its batch
    with it. Returns ``False`` when the writer is being stopped.
    """
    for draft in batch:
        try:
            await append_events(conversation_id, [draft])
        except LookupError:
            return True
        except Exception:
            logger.warning(
                "Failed to write %s of conversation %s", draft.type, conversation_id, exc_info=True
            )
            if cancel_requested():
                return False
    return True


async def drain(conversation_id: str, *, timeout: float | None = None) -> bool:
    """Wait until what this process recorded for the conversation is written.

    At most *timeout* seconds; returns whether it is. The write is a task
    of its own: it goes on when the wait gives up or is cancelled.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        queue = _QUEUES.get(conversation_id)
        task = queue.task if queue is not None else None
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            return True
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        # ``asyncio.wait`` leaves the task alone on a timeout and when the
        # waiter is cancelled.
        await asyncio.wait({task}, timeout=remaining)


def record_event_soon(
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """Queue one event and return; a failure is logged, never raised.

    For a writer that holds a database connection, or must not wait for
    the log: the write happens in the background, in the order recorded.
    The event belongs to *turn_id*, or to the turn it is recorded from
    inside, or to none.
    """
    if not conversation_id:
        return
    try:
        data, chars = (None, None) if payload is None else _snapshot(payload)
        _enqueue(
            conversation_id,
            [
                EventDraft(
                    event_type,
                    data,
                    at=datetime.now(UTC),
                    turn_id=turn_id or _CURRENT_TURN.get(),
                    snapshot_chars=chars,
                )
            ],
        )
    except Exception:
        logger.warning(
            "Failed to record %s for conversation %s",
            event_type,
            conversation_id,
            exc_info=True,
        )


async def record_event(
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    turn_id: str | None = None,
) -> None:
    """Record one event and wait for it to be written; a failure is logged, never raised.

    For writers outside a turn's own stream (the inject endpoint, a
    question being answered): the log must not break what it observes,
    nor hold it up for more than :data:`DIRECT_WRITE_WAIT_SECONDS`.
    """
    if not conversation_id:
        return
    record_event_soon(conversation_id, event_type, payload, turn_id=turn_id)
    await drain(conversation_id, timeout=DIRECT_WRITE_WAIT_SECONDS)


# -- After the caller's transaction ------------------------------------------

_AFTER_COMMIT = "conversation_events_after_commit"
_session_hooks_installed = False


def _install_session_hooks() -> None:
    global _session_hooks_installed
    if _session_hooks_installed:
        return
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    def _committed(session: Session) -> None:
        for conversation_id, event_type, payload, turn_id in session.info.pop(_AFTER_COMMIT, ()):
            record_event_soon(conversation_id, event_type, payload, turn_id=turn_id)

    def _rolled_back(session: Session, *_args: Any) -> None:
        session.info.pop(_AFTER_COMMIT, None)

    event.listen(Session, "after_commit", _committed)
    event.listen(Session, "after_soft_rollback", _rolled_back)
    _session_hooks_installed = True


def record_after_commit(
    db: Any,
    conversation_id: str | None,
    event_type: str,
    payload: Mapping[str, Any] | None = None,
) -> None:
    """Record one event if and when *db*'s transaction commits.

    For a change the event reports that is not durable yet: rolled back,
    nothing is logged. *db* is a session, async or not, with the change
    already made in it. The write is queued at the commit and happens in
    the background.

    What this relies on, and the callers keep to:

    - no SAVEPOINT in *db* between this call and the commit. Releasing one
      counts as a commit and writes the event even if the outer
      transaction then rolls back; rolling one back drops every event
      recorded in *db* so far, the outer transaction's included;
    - the transaction ends in a commit or a rollback, not in ``close()``.
      A session closed with the event still held and then used again
      writes it at its next commit.
    """
    if not conversation_id:
        return
    _install_session_hooks()
    session = getattr(db, "sync_session", db)
    kept = None if payload is None else dict(payload)
    session.info.setdefault(_AFTER_COMMIT, []).append(
        (conversation_id, event_type, kept, _CURRENT_TURN.get())
    )


def message_payload(
    *,
    message_id: str,
    content: str | None,
    message_type: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The payload of a ``message.*`` event for one row of ``messages``."""
    kept = (
        {k: v for k, v in metadata.items() if k not in MESSAGE_METADATA_OMITTED}
        if metadata
        else None
    )
    return {
        "message_id": message_id,
        "content": content,
        "message_type": message_type,
        "metadata": kept or None,
    }


# ---------------------------------------------------------------------------
# From a turn's stream events
# ---------------------------------------------------------------------------


def _without(data: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in keys}


def event_from_sse(event: str, data: Any) -> EventDraft | None:
    """Map one stream event of a chat turn to a log event, or ``None`` to skip it.

    Skipped: token deltas (the finished text is logged once), the answer
    stream (the assistant message carries it), step titles and other
    decoration, and confirmation and question cards (logged by the
    confirmation service when it creates the request). A stream event this function does not know is kept as
    ``other`` so that a new one is not lost silently.
    """
    body: Mapping[str, Any] = data if isinstance(data, Mapping) else {"value": data}
    if event == "step":
        kind, status = body.get("type"), body.get("status")
        if kind == "thinking":
            if status == "start":
                return EventDraft(MODEL_STARTED, {"iteration": body.get("iteration")})
            if status == "done":
                return EventDraft(MODEL_FINISHED, _without(body, "type", "status"))
            return None
        if kind == "iteration":
            if status == "start":
                return EventDraft(TOOL_STARTED, _without(body, "type", "status", "reasoning"))
            if status == "progress":
                return EventDraft(TOOL_PROGRESS, _without(body, "type", "status"))
            return EventDraft(TOOL_FINISHED, _without(body, "type", "status", "reasoning"))
        return None
    if event == "step_progress":
        kind = body.get("event")
        if kind == "started":
            return EventDraft(STEP_STARTED, _without(body, "event"))
        if kind == "completed":
            return EventDraft(STEP_FINISHED, _without(body, "event"))
        if kind == "iteration":
            if body.get("type") != "tool_call":
                return None
            tool = _without(body, "event", "type", "status", "reasoning")
            if body.get("status") == "start":
                return EventDraft(TOOL_STARTED, _without(tool, "observation", "error"))
            if body.get("status") == "progress":
                return EventDraft(TOOL_PROGRESS, _without(tool, "observation", "error"))
            return EventDraft(TOOL_FINISHED, tool)
        if kind == "thinking_delta":
            return None
        return EventDraft(STEP_VERIFICATION, dict(body))
    if event == "phase":
        return EventDraft(PHASE_CHANGED, dict(body))
    if event == "compact":
        return EventDraft(CONTEXT_COMPACTED, dict(body))
    if event == "inject":
        return EventDraft(INJECT_ABSORBED, _without(body, "type"))
    if event == "error":
        return EventDraft(TURN_ERROR, dict(body))
    if event == "guardrail_tripwired":
        return EventDraft(TURN_BLOCKED, dict(body))
    if event == "suggestions":
        return EventDraft(SUGGESTIONS_GENERATED, dict(body))
    if event in ("answer", "done", "step_title", "post_processing"):
        return None
    if event in ("awaiting_confirmation", "awaiting_user_question"):
        # Logged where the request is created, under the conversation the
        # request names: the stream it is shown on is found by agent and
        # user, and two conversations of one user can share those.
        return None
    return EventDraft(OTHER, {"event": event, "data": data})


class TurnEventRecorder:
    """What one chat turn writes its events through.

    :meth:`record` and :meth:`observe_sse` are synchronous and never raise:
    they put the event on the conversation's queue, which a background
    task writes in order. The task is not part of the request, so a turn
    whose client went away still gets its ``turn.ended`` written.
    """

    def __init__(self, conversation_id: str, *, turn_id: str | None = None) -> None:
        self.conversation_id = conversation_id
        self.turn_id = turn_id or str(uuid.uuid4())
        self._outcome: str | None = None
        self._closed = False
        # Where a tool of the turn comes from, by its name (see
        # :func:`tool_source`); set once the turn's tools are known. A tool
        # call event then says it in ``tool_source``.
        self.tool_source: Callable[[str], str] | None = None
        # The end is written by whoever closes the turn's run record
        # (:meth:`hold_end`); :meth:`end` then does nothing.
        self._end_held = False
        self._progress_logged = 0

    @property
    def ended(self) -> bool:
        """Whether :meth:`end` was called."""
        return self._closed

    def record(self, event_type: str, payload: Mapping[str, Any] | None = None) -> None:
        """Queue one event for writing. After :meth:`end` nothing more is taken."""
        if self._closed:
            return
        try:
            # Copied here, while the caller's dict is what it was at the
            # time; redacted and cut where it is written.
            data, chars = (None, None) if payload is None else _snapshot(payload)
        except Exception:
            logger.warning(
                "Dropping %s of conversation %s: payload is not JSON data",
                event_type,
                self.conversation_id,
                exc_info=True,
            )
            return
        draft = EventDraft(
            event_type, data, at=datetime.now(UTC), turn_id=self.turn_id, snapshot_chars=chars
        )
        try:
            _enqueue(self.conversation_id, [draft])
        except RuntimeError:
            # No running loop: nothing can write it.
            logger.warning("No event loop to record %s on", event_type)

    def message(
        self,
        role: str,
        *,
        message_id: str,
        content: str | None,
        message_type: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Record that a row was added to ``messages``."""
        self.record(
            f"message.{role}",
            message_payload(
                message_id=message_id,
                content=content,
                message_type=message_type,
                metadata=metadata,
            ),
        )

    def observe_sse(self, event: str, data: Any) -> None:
        """Record what a stream event of the turn says, if it says anything."""
        try:
            draft = event_from_sse(event, data)
        except Exception:
            logger.warning("Could not map stream event %s to a log event", event, exc_info=True)
            return
        if event == "done":
            self._outcome = REASON_COMPLETED
        elif event == "guardrail_tripwired":
            self._outcome = REASON_BLOCKED
        elif event == "error" and self._outcome is None:
            self._outcome = REASON_FAILED
        if draft is not None and draft.type == TOOL_PROGRESS:
            if self._progress_logged >= MAX_PROGRESS_EVENTS_PER_TURN:
                return
            self._progress_logged += 1
        if draft is not None:
            payload = draft.payload
            if (
                draft.type in (TOOL_STARTED, TOOL_FINISHED, TOOL_PROGRESS)
                and self.tool_source is not None
                and isinstance(payload, Mapping)
            ):
                name = payload.get("tool_name")
                try:
                    source = self.tool_source(name) if isinstance(name, str) else TOOL_UNREGISTERED
                except Exception:
                    logger.warning("Could not tell where tool %r comes from", name, exc_info=True)
                    source = TOOL_UNREGISTERED
                payload = {**payload, "tool_source": source}
            self.record(draft.type, payload)

    @property
    def outcome(self) -> str | None:
        """How the turn has ended so far: completed, failed, blocked,
        cancelled, or ``None`` (nothing yet; it ends as interrupted)."""
        return self._outcome

    def cancelled(self) -> None:
        """The turn is being stopped by its user; it ends as cancelled.

        A turn that already finished, failed or was blocked keeps that.
        """
        if self._outcome is None:
            self._outcome = REASON_CANCELLED

    def error(self, payload: Mapping[str, Any]) -> None:
        """Record an error the turn did not put on its stream as one."""
        if self._outcome is None:
            self._outcome = REASON_FAILED
        self.record(TURN_ERROR, payload)

    def end(self) -> None:
        """Record how the turn ended. Once; later calls do nothing.

        A turn that neither finished, failed nor was blocked was cut
        short: its client went away or it was cancelled.
        """
        if self._closed or self._end_held:
            return
        self.record(TURN_ENDED, {"reason": self._outcome or REASON_INTERRUPTED})
        # A turn's task that is slow to stop may still report; ``turn.ended``
        # stays the turn's last event.
        self._closed = True

    def hold_end(self) -> None:
        """Leave ``turn.ended`` to :meth:`end_as`: the turn has a run record,
        and the end is written by whoever closes it, once."""
        self._end_held = True

    def end_as(self, reason: str, extra: Mapping[str, Any] | None = None) -> None:
        """Record ``turn.ended`` with *reason* and close. Once; later calls do nothing."""
        if self._closed:
            return
        self.record(TURN_ENDED, {"reason": reason, **(extra or {})})
        self._closed = True

    def close_silently(self) -> None:
        """Take nothing more, and write no end: someone else ended the turn."""
        self._closed = True

    async def flush(self, *, timeout: float | None = None) -> bool:
        """Wait until everything recorded so far is written, at most *timeout* seconds.

        Returns whether it is. The write goes on in the background when
        the wait gives up or the waiter is cancelled.
        """
        return await drain(self.conversation_id, timeout=timeout)


def enter_turn(turn_id: str | None) -> None:
    """Say which turn the current task is running (``None``: none).

    Tasks started from here on inherit it, so an event recorded from
    inside the turn by :func:`record_event_soon` or
    :func:`record_after_commit` names its turn.
    """
    _CURRENT_TURN.set(turn_id)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


class EventLike(Protocol):
    """What :func:`project_history` reads of an event."""

    @property
    def seq(self) -> int: ...
    @property
    def type(self) -> str: ...
    @property
    def payload(self) -> Any: ...
    @property
    def truncated(self) -> bool: ...


async def load_events(
    db: Any,
    conversation_id: str,
    *,
    after_seq: int = 0,
    limit: int | None = None,
) -> list[Any]:
    """The conversation's events with ``seq > after_seq``, oldest first."""
    from sqlalchemy import select

    from fim_one.db.models import ConversationEvent

    stmt = (
        select(ConversationEvent)
        .where(
            ConversationEvent.conversation_id == conversation_id,
            ConversationEvent.seq > after_seq,
        )
        .order_by(ConversationEvent.seq)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await db.execute(stmt)).scalars().all())


async def ended_seqs(
    db: Any, conversation_id: str, turn_ids: Iterable[str], *, up_to: int | None = None
) -> dict[str, int]:
    """The ``seq`` of each turn's first ``turn.ended`` in the conversation.

    A turn closed from outside its task (a stop or the sweep from another
    server process, the shutdown) gets its ``turn.ended`` from whoever
    closed it, while the process that ran it may still log a few events
    of it until it learns of the close. Readers of the log treat a turn's
    events after its ``turn.ended`` as not part of it.
    """
    from sqlalchemy import func, select

    from fim_one.db.models import ConversationEvent

    wanted = {t for t in turn_ids if t}
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(ConversationEvent.turn_id, func.min(ConversationEvent.seq))
            .where(
                ConversationEvent.conversation_id == conversation_id,
                ConversationEvent.turn_id.in_(wanted),
                ConversationEvent.type == TURN_ENDED,
                # Only up to the page being read: the unique index on
                # (conversation_id, seq) bounds the scan.
                *(() if up_to is None else (ConversationEvent.seq <= up_to,)),
            )
            .group_by(ConversationEvent.turn_id)
        )
    ).all()
    return {str(turn): int(seq) for turn, seq in rows}


async def inject_is_waiting(db: Any, conversation_id: str, inject_id: str) -> bool:
    """Whether the log has *inject_id* injected and neither absorbed nor recalled.

    What this process recorded is written first (at most
    :data:`DIRECT_WRITE_WAIT_SECONDS`). A plan turn logs what it absorbs
    without the id, so for it this tells only that the message was injected.
    """
    from sqlalchemy import select

    from fim_one.db.models import ConversationEvent

    await drain(conversation_id, timeout=DIRECT_WRITE_WAIT_SECONDS)
    rows = (
        await db.execute(
            select(ConversationEvent.type, ConversationEvent.payload).where(
                ConversationEvent.conversation_id == conversation_id,
                ConversationEvent.type.in_((MESSAGE_USER, INJECT_ABSORBED, INJECT_RECALLED)),
            )
        )
    ).all()
    injected = False
    for event_type, payload in rows:
        if not isinstance(payload, dict) or payload.get("inject_id", payload.get("id")) != inject_id:
            continue
        if event_type == MESSAGE_USER:
            injected = True
        else:
            return False
    return injected


@dataclass
class ProjectedMessage:
    """A row of ``messages`` as rebuilt from the event log."""

    id: str
    role: str
    content: str | None
    message_type: str
    metadata: dict[str, Any] | None = None
    seq: int = 0
    # The event's payload was cut, so content or metadata is incomplete.
    truncated: bool = False


def project_history(events: Iterable[EventLike]) -> list[ProjectedMessage]:
    """Rebuild the conversation's messages from its events.

    One message per ``message.*`` event, in ``seq`` order. The metadata is
    the stored row's without :data:`MESSAGE_METADATA_OMITTED`; follow-up
    suggestions, which the chat endpoint adds to the assistant row after
    it is written, are taken from the ``suggestions.generated`` event.
    """
    history: list[ProjectedMessage] = []
    ended: set[str] = set()
    for event in sorted(events, key=lambda e: e.seq):
        # A turn's events after its ``turn.ended`` are not part of it (see
        # :func:`ended_seqs`).
        turn = getattr(event, "turn_id", None)
        if turn and turn in ended:
            continue
        if turn and event.type == TURN_ENDED:
            ended.add(turn)
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.type.startswith("message."):
            metadata = payload.get("metadata")
            history.append(
                ProjectedMessage(
                    id=str(payload.get("message_id") or ""),
                    role=event.type.split(".", 1)[1],
                    content=payload.get("content"),
                    message_type=str(payload.get("message_type") or "text"),
                    metadata=dict(metadata) if isinstance(metadata, dict) else None,
                    seq=event.seq,
                    truncated=bool(event.truncated),
                )
            )
        elif event.type == SUGGESTIONS_GENERATED:
            items = payload.get("items")
            if not items:
                continue
            for message in reversed(history):
                if message.role == "assistant":
                    message.metadata = {**(message.metadata or {}), "suggestions": items}
                    break
    return history
