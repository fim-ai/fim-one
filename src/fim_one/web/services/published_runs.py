"""Running agents and workflows for callers outside the portal.

The published API (``fim_one.web.api.published``), the MCP endpoint
(``fim_one.web.api.mcp_server``) and the task center's retry
(``fim_one.web.api.tasks``) start agent turns and workflow runs through
here. Nothing here runs a second engine: an agent turn is a chat turn
(``fim_one.web.api.chat``), admitted and recorded like one (its run record
in ``chat_turn_runs``, its keep-running admission limit, its usage meter);
a workflow run goes through the run service like every other run.

What differs from the portal's chat is only where the turn was asked for:
its usage is recorded with that entry (``api`` / ``mcp``), and so is its
run record.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from fim_one.core.assembly.principal import AuthMethod, Principal, resolve_principal
from fim_one.core.conversation_events import MESSAGE_ASSISTANT
from fim_one.core.usage.meter import open_meter
from fim_one.web.exceptions import AppError

logger = logging.getLogger(__name__)

__all__ = [
    "Caller",
    "StartedTurn",
    "TurnResult",
    "authenticate",
    "read_turn",
    "run_turn_to_end",
    "run_workflow_to_end",
    "start_agent_turn",
]

# Longest a message to an agent may be through these entries.
MAX_INPUT_CHARS = 100_000


@dataclass(frozen=True)
class Caller:
    """Who a published entry acts for, and what their account says about them."""

    principal: Principal
    system_instructions: str | None = None
    preferred_language: str | None = None
    timezone: str | None = None
    # The account's username or email, for audit records.
    label: str | None = None


def _bearer(request: Request) -> str | None:
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    return (credential.strip() or None) if scheme.lower() == "bearer" else None


async def authenticate(request: Request) -> Caller:
    """The caller of a published entry: an API key, or a signed-in session.

    A scoped key reaches these routes only with ``agents:invoke``
    (``fim_one.web.api_key_scopes``). Nothing else is accepted: an embed
    token and an organization token have their own routes, and a stream
    ticket is for the chat stream endpoints (it would otherwise carry a
    key holding only ``chat`` past the scope check above).
    """
    from fim_one.db import create_session
    from fim_one.web.api import chat
    from fim_one.web.api_key_scopes import enforce_api_key_scopes
    from fim_one.web.auth import _authenticate_api_key

    token = _bearer(request)
    if not token:
        raise AppError("authentication_required", status_code=401)
    if token.startswith("fim_"):
        async with create_session() as session:
            user, scopes = await _authenticate_api_key(token, session)
            enforce_api_key_scopes(request, scopes)
            principal = await resolve_principal(
                session,
                user_id=user.id,
                auth=AuthMethod.API_KEY,
                scopes=frozenset(scopes) if scopes is not None else None,
                user=user,
            )
            return Caller(
                principal=principal,
                system_instructions=user.system_instructions,
                preferred_language=user.preferred_language,
                timezone=getattr(user, "timezone", None),
                label=user.username or user.email,
            )
    # Not an API key: an access token only (the resolver's defaults).
    principal_or_none, instructions, language, timezone = await chat._resolve_user(
        token, allow_embed=False, allow_ticket=False
    )
    if principal_or_none is None:
        raise AppError("authentication_required", status_code=401)
    return Caller(
        principal=principal_or_none,
        system_instructions=instructions,
        preferred_language=language,
        timezone=timezone,
    )


# ---------------------------------------------------------------------------
# Agent turns
# ---------------------------------------------------------------------------


@dataclass
class StartedTurn:
    """A turn that was admitted: its response, and where its results are kept."""

    response: StreamingResponse
    conversation_id: str
    # ``None`` only when the record could not be written (the database is
    # failing): the turn then runs tied to its response, as before records.
    turn_id: str | None


def check_input(text: str) -> str:
    """The message for the agent, refused when empty or too long."""
    if not text or not text.strip():
        raise AppError("invoke_input_required", status_code=422, detail="input is required")
    if len(text) > MAX_INPUT_CHARS:
        raise AppError(
            "invoke_input_too_long",
            status_code=422,
            detail=f"input is longer than {MAX_INPUT_CHARS} characters",
            detail_args={"limit": MAX_INPUT_CHARS},
        )
    return text


async def _conversation_of(conversation_id: str, user_id: str) -> tuple[str | None, str]:
    """``(agent_id, mode)`` of the user's conversation; 404 when it is not theirs."""
    from fim_one.db import create_session
    from fim_one.db.models import Conversation

    async with create_session() as session:
        row = (
            await session.execute(
                select(Conversation.agent_id, Conversation.mode).where(
                    Conversation.id == conversation_id, Conversation.user_id == user_id
                )
            )
        ).one_or_none()
    if row is None:
        raise AppError("conversation_not_found", status_code=404)
    return row[0], str(row[1] or "react")


async def _agent_mode(agent_id: str) -> str:
    from fim_one.db import create_session
    from fim_one.db.models import Agent

    async with create_session() as session:
        mode = (
            await session.execute(select(Agent.execution_mode).where(Agent.id == agent_id))
        ).scalar_one_or_none()
    return str(mode or "react")


async def _new_conversation(
    user_id: str, agent_cfg: dict[str, Any], query: str, mode: str
) -> str:
    """A conversation for a turn asked for with none: the agent's, titled by the message."""
    from fim_one.db import create_session
    from fim_one.db.models import Conversation

    model_cfg = agent_cfg.get("model_config_json")
    model_name = None
    if isinstance(model_cfg, dict):
        model_name = model_cfg.get("model_name") or model_cfg.get("model")
    title = " ".join(query.split())[:80] or str(agent_cfg.get("name") or "")
    conversation = Conversation(
        user_id=user_id,
        title=title,
        mode=mode if mode in ("react", "dag", "auto") else "react",
        agent_id=agent_cfg.get("agent_id"),
        model_name=model_name or os.environ.get("LLM_MODEL", "") or None,
    )
    async with create_session() as session:
        session.add(conversation)
        await session.commit()
        return str(conversation.id)


async def _refuse_early(
    *,
    user_id: str,
    conversation_id: str | None,
    keep_running: bool,
    entry: str | None,
) -> None:
    """Refuse now a turn that its admission (``chat_turns.open_turn``) would refuse anyway.

    The admission comes after work this entry does for the call: it makes
    a conversation, and the turn asks a model before it is admitted. A call
    past one of the caller's limits, or into a conversation whose running
    turn does not allow it, is answered here with the admission's own error
    before any of that is done.

    Three of the admission's refusals: calls tied to their connection,
    background turns, the conversation's running turn. The fourth, the
    caller's turns at once of every kind, is not repeated here:
    ``chat._admit_turn`` refuses it before this is called.

    A read without the admission's lock, of the same records with the same
    conditions. The admission still decides: two calls can pass here
    together and one of them be refused there. A running turn whose process
    is gone is not counted here, so that the admission can close its record
    and go on. When the read itself fails, nothing is refused.
    """
    from sqlalchemy import func

    from fim_one.core.utils import cancel_requested
    from fim_one.core.workflow.run_service import db_seconds_ago
    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun
    from fim_one.web.services import chat_turns

    invoked = entry is not None and not keep_running
    refusal: AppError | None = None
    try:
        async with create_session() as db:
            alive = func.coalesce(
                ChatTurnRun.heartbeat_at, ChatTurnRun.started_at
            ) >= db_seconds_ago(db.get_bind().dialect.name, chat_turns.STALE_SECONDS)
            running = [
                ChatTurnRun.user_id == user_id,
                ChatTurnRun.status == chat_turns.STATUS_RUNNING,
            ]
            if invoked:
                count = (
                    await db.execute(
                        select(func.count())
                        .select_from(ChatTurnRun)
                        .where(
                            *running,
                            ChatTurnRun.keep_running.is_(False),
                            ChatTurnRun.entry.is_not(None),
                            alive,
                        )
                    )
                ).scalar_one()
                if count >= chat_turns.MAX_INVOKES_PER_USER:
                    refusal = AppError(
                        "too_many_concurrent_invokes",
                        status_code=429,
                        detail=(
                            f"{count} of your calls are already running. Wait for "
                            "one to finish, or submit the call with /invoke/async."
                        ),
                        detail_args={"limit": chat_turns.MAX_INVOKES_PER_USER},
                        headers={"Retry-After": "5"},
                    )
            if refusal is None and keep_running:
                count = (
                    await db.execute(
                        select(func.count())
                        .select_from(ChatTurnRun)
                        .where(*running, ChatTurnRun.keep_running.is_(True))
                    )
                ).scalar_one()
                if count >= chat_turns.MAX_KEEP_RUNNING_PER_USER:
                    refusal = AppError(
                        "too_many_background_turns",
                        status_code=429,
                        detail=(
                            f"{count} of your turns are already running in the "
                            "background. Wait for one to finish or stop one."
                        ),
                        detail_args={"limit": chat_turns.MAX_KEEP_RUNNING_PER_USER},
                    )
            if refusal is None and conversation_id is not None:
                # A turn that keeps running is alone in its conversation; two
                # turns tied to their clients may run side by side.
                blocking = [
                    ChatTurnRun.conversation_id == conversation_id,
                    ChatTurnRun.status == chat_turns.STATUS_RUNNING,
                    alive,
                ]
                if not keep_running:
                    blocking.append(ChatTurnRun.keep_running.is_(True))
                blocked = (
                    await db.execute(select(ChatTurnRun.turn_id).where(*blocking).limit(1))
                ).scalar_one_or_none() is not None
                if blocked:
                    refusal = AppError(
                        "turn_already_running",
                        status_code=409,
                        detail=(
                            "A turn is already running in this conversation. "
                            "Wait for it or stop it."
                        ),
                    )
    except Exception:
        if cancel_requested():
            raise
        logger.warning(
            "Could not look at the running turns of user %s; the admission decides",
            user_id,
            exc_info=True,
        )
        return
    if refusal is not None:
        raise refusal


async def _discard_conversation(conversation_id: str) -> None:
    """Remove the conversation made for a call whose turn did not start.

    Only while it is still empty: no run record (an admitted turn has one,
    also when its caller went away at once) and no message.
    """
    from sqlalchemy import delete

    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun, Conversation, Message

    try:
        async with create_session() as session:
            used = (
                await session.execute(
                    select(ChatTurnRun.turn_id)
                    .where(ChatTurnRun.conversation_id == conversation_id)
                    .limit(1)
                )
            ).first() or (
                await session.execute(
                    select(Message.id).where(Message.conversation_id == conversation_id).limit(1)
                )
            ).first()
            if used:
                return
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()
    except Exception:
        logger.warning(
            "Could not remove conversation %s of a call that did not start",
            conversation_id,
            exc_info=True,
        )


async def start_agent_turn(
    request: Request,
    caller: Caller,
    *,
    agent_id: str | None,
    conversation_id: str | None,
    query: str,
    keep_running: bool,
    entry: str,
) -> StartedTurn:
    """Admit and start one turn of *agent_id* for *caller*.

    With no *conversation_id* a new conversation of the agent is made, once
    the agent is known to be usable and the turn is not one its admission
    would refuse (one call too many for the caller, a conversation whose
    running turn does not allow it): a refused call leaves no conversation
    behind, asks no model and meters nothing. ``chat._admit_turn`` refuses
    a call past the caller's turns at once of every kind and holds the
    call's place from there; the limits of calls tied to their connection
    and of background turns, and the conversation's running turn, are
    decided by the turn's own admission, after its first model call, so
    they are looked at here first (``_refuse_early``). A call refused all
    the same, or that fails before its turn starts, gives its place back
    and has the conversation made for it removed.
    A given conversation must be the caller's and the agent's.
    The turn runs in the agent's execution mode (ReAct, plan or Auto).
    """
    from fim_one.web.api import chat
    from fim_one.web.services import agent_runtime

    principal = caller.principal
    check_input(query)
    # Before a conversation is made for the call: its title is the message.
    await chat._refuse_sensitive_words(query)
    recorded_entry = entry if entry in chat._RECORDED_ENTRIES else None
    created: str | None = None
    if conversation_id is not None:
        bound_agent, conversation_mode = await _conversation_of(
            conversation_id, principal.user_id
        )
        if agent_id is not None and bound_agent != agent_id:
            raise AppError(
                "conversation_agent_mismatch",
                status_code=409,
                detail="The conversation belongs to another agent",
            )
        agent_id = bound_agent
    elif agent_id is None:
        raise AppError("resource_not_found", status_code=404, detail="Agent not found")
    # Takes the call's place among the caller's turns at once (refused with
    # 429 ``too_many_concurrent_turns`` past it) and holds it until the
    # turn's own admission; gives it back itself when it refuses.
    agent_cfg, quota = await chat._admit_turn(principal, conversation_id, agent_id)
    meter = None
    try:
        if conversation_id is not None:
            await _refuse_early(
                user_id=principal.user_id,
                conversation_id=conversation_id,
                keep_running=keep_running,
                entry=recorded_entry,
            )
            mode = await _agent_mode(agent_id) if agent_id else conversation_mode
        else:
            assert agent_id is not None
            if agent_cfg is None:
                raise AppError("resource_not_found", status_code=404, detail="Agent not found")
            await _refuse_early(
                user_id=principal.user_id,
                conversation_id=None,
                keep_running=keep_running,
                entry=recorded_entry,
            )
            mode = await _agent_mode(agent_id)
            conversation_id = await _new_conversation(
                principal.user_id, agent_cfg, query, mode
            )
            created = conversation_id

        ctx = agent_runtime.call_context(principal, agent_cfg, conversation_id=conversation_id)
        meter = open_meter(chat._turn_scope(ctx, conversation_id, entry))
        admitted = chat._AdmittedTurn(
            principal=principal,
            system_instructions=caller.system_instructions,
            preferred_language=caller.preferred_language,
            timezone=caller.timezone,
            agent_cfg=agent_cfg,
            quota=quota,
            meter=meter,
        )
        body = chat.ChatStreamRequest(
            q=query,
            conversation_id=conversation_id,
            agent_id=agent_id,
            keep_running=keep_running,
        )
        if mode == "dag":
            response = await chat._dag_turn(request, body, admitted)
        elif mode == "auto":
            response = await chat._auto_turn(request, body, admitted)
        else:
            response = await chat._react_turn(request, body, admitted)
    except BaseException:
        # Whatever stopped the call between its admission and its turn
        # starting: the place it held is free again at once (not when the
        # reservation would lapse), and nothing made for it stays.
        chat._give_up_place()
        chat._done_preparing()
        try:
            if meter is not None:
                await meter.close()
        finally:
            if created is not None:
                # In a task of its own: a caller that went away does not
                # stop the removal half-way.
                await asyncio.shield(asyncio.ensure_future(_discard_conversation(created)))
        raise
    turn_id = response.headers.get("x-turn-id")
    response.headers["X-Conversation-Id"] = conversation_id
    return StartedTurn(response=response, conversation_id=conversation_id, turn_id=turn_id)


def detach(started: StartedTurn) -> None:
    """Nobody reads this turn's response: it runs on its own (it keeps running)."""
    from fim_one.web.services import chat_turns

    if started.turn_id is None:
        return
    handle = chat_turns.local_turn(started.turn_id)
    if handle is not None:
        # Its frames are not queued for a response that is never read.
        handle.watched = False


def _sse_frames(buffer: str) -> tuple[list[tuple[str, Any]], str]:
    """The complete frames at the start of *buffer*, and what is left of it."""
    frames: list[tuple[str, Any]] = []
    while "\n\n" in buffer:
        block, buffer = buffer.split("\n\n", 1)
        name: str | None = None
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if name is None:
            continue
        raw = "\n".join(data_lines)
        try:
            data: Any = json.loads(raw) if raw else None
        except ValueError:
            data = raw
        # A frame the turn also stores carries its cursor around the payload.
        if isinstance(data, dict) and set(data) == {"cursor", "data"}:
            data = data["data"]
        frames.append((name, data))
    return frames, buffer


@dataclass
class TurnResult:
    """How a turn ended, as a caller outside the portal is told."""

    run_id: str | None
    conversation_id: str
    status: str
    answer: str | None = None
    error_code: str | None = None
    usage: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "kind": "agent",
            "conversation_id": self.conversation_id,
            "status": self.status,
            "answer": self.answer,
            "error_code": self.error_code,
            "usage": self.usage,
            **self.extra,
        }


async def _client_left(request: Request) -> None:
    """Return once the request's client has gone away.

    Waits on the request's receive channel. ``request.is_disconnected()``
    cannot be asked instead: it looks at the channel without waiting, and
    behind the application's HTTP middleware (``BaseHTTPMiddleware``) a
    look that does not wait never reaches the server, so it answers
    ``False`` for as long as no response is being sent. A streamed response
    waits on the channel itself; an entry that answers in one piece has to.

    A channel that fails (it raises, for instance on a message it did not
    expect after the body) says nothing about the client: the caller is
    taken to be still there, and this never returns. Stopping would end a
    turn someone may be waiting for; the time limit of an invoke still
    bounds the wait.
    """
    try:
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return
    except Exception as exc:
        # The middleware's task group wraps what the channel raised.
        cause: BaseException = exc
        while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
            cause = cause.exceptions[0]
        logger.warning(
            "Cannot tell whether the caller of %s is still there (%s); "
            "taking it to be",
            request.url.path,
            type(cause).__name__,
        )
    await asyncio.Event().wait()


def _stop_turn(started: StartedTurn, reason: str | None) -> bool:
    """Ask the turn to stop, as ``interrupted``; whether this process runs it."""
    from fim_one.web.services import chat_turns

    handle = chat_turns.local_turn(started.turn_id) if started.turn_id else None
    if handle is None:
        return False
    handle.request_stop(chat_turns.STATUS_INTERRUPTED, reason)
    return True


async def run_turn_to_end(request: Request, started: StartedTurn) -> TurnResult:
    """Wait for a turn tied to *request* and say how it ended.

    For the entries that answer in one piece (a synchronous invoke, an MCP
    tool call). The turn is stopped when the request's client goes away,
    and when it has run for ``chat_turns.MAX_INVOKE_SECONDS`` (its record
    then says ``interrupted``, with ``time_limit``): nobody is waiting for
    a turn whose caller left, and a caller that sends the call again must
    not find the earlier one still working.

    The status is the run record's (``completed``, ``failed``, ``cancelled``,
    ``interrupted``); a turn without a record is ``completed`` when it sent
    its answer.
    """
    from fim_one.web.services import chat_turns

    reader = asyncio.ensure_future(_read_turn(started))
    leaving = asyncio.ensure_future(_client_left(request))
    try:
        done, _ = await asyncio.wait(
            {reader, leaving},
            timeout=chat_turns.MAX_INVOKE_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if reader not in done:
            left = leaving in done
            logger.info(
                "Turn %s: %s; stopping it",
                started.turn_id,
                "its caller went away" if left else "it ran past the time limit of an invoke",
            )
            if _stop_turn(started, None if left else chat_turns.TIME_LIMIT):
                # The turn winds down and ends its stream itself.
                await asyncio.wait({reader}, timeout=chat_turns.STOP_WAIT_SECONDS)
            if not reader.done():
                # No record to stop it by (or it is slow to stop): closing
                # its stream stops a turn tied to its connection.
                reader.cancel()
                await asyncio.wait({reader})
            if reader.cancelled():
                return await _unread_result(started)
        return reader.result()
    finally:
        leaving.cancel()
        if not reader.done():
            # This request's own task is being cancelled.
            _stop_turn(started, None)
            reader.cancel()


async def _unread_result(started: StartedTurn) -> TurnResult:
    """How a turn ended whose stream was closed before its end."""
    from fim_one.web.services import chat_turns

    status = chat_turns.STATUS_INTERRUPTED
    error_code: str | None = None
    if started.turn_id is not None:
        record = await _turn_row(started.turn_id)
        if record is not None and record.status != chat_turns.STATUS_RUNNING:
            status, error_code = str(record.status), record.error_code
    return TurnResult(
        run_id=started.turn_id,
        conversation_id=started.conversation_id,
        status=status,
        error_code=error_code,
    )


async def _read_turn(started: StartedTurn) -> TurnResult:
    """Read a turn's stream to its end; how it ended."""
    done: dict[str, Any] | None = None
    error_code: str | None = None
    buffer = ""
    failed = False
    iterator = started.response.body_iterator
    try:
        async for chunk in iterator:
            text = chunk.decode() if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            frames, buffer = _sse_frames(buffer + text)
            for name, data in frames:
                if name == "done" and isinstance(data, dict):
                    done = data
                elif name == "error" and isinstance(data, dict):
                    error_code = str(data.get("code") or "turn_error")
                elif name == "guardrail_tripwired":
                    error_code = "guardrail_tripwired"
    except Exception:
        failed = True
        logger.warning("Turn %s failed", started.turn_id, exc_info=True)
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
    status = "completed" if done is not None and not failed else "failed"
    if started.turn_id is not None:
        record = await _turn_row(started.turn_id)
        if record is not None:
            status = str(record.status)
            error_code = error_code or record.error_code
    usage = done.get("usage") if done is not None else None
    return TurnResult(
        run_id=started.turn_id,
        conversation_id=started.conversation_id,
        status=status,
        answer=(str(done.get("answer")) if done and done.get("answer") is not None else None),
        error_code=error_code if status != "completed" else None,
        usage=usage if isinstance(usage, dict) else None,
    )


async def _turn_row(turn_id: str, user_id: str | None = None) -> Any:
    from fim_one.db import create_session
    from fim_one.db.models import ChatTurnRun

    async with create_session() as session:
        query = select(ChatTurnRun).where(ChatTurnRun.turn_id == turn_id)
        if user_id is not None:
            query = query.where(ChatTurnRun.user_id == user_id)
        return (await session.execute(query)).scalar_one_or_none()


async def turn_answer(conversation_id: str, turn_id: str) -> str | None:
    """The answer a turn stored, in full (its event may carry a cut copy)."""
    from fim_one.db import create_session
    from fim_one.db.models import ConversationEvent, Message

    async with create_session() as session:
        payload = (
            await session.execute(
                select(ConversationEvent.payload)
                .where(
                    ConversationEvent.conversation_id == conversation_id,
                    ConversationEvent.turn_id == turn_id,
                    ConversationEvent.type == MESSAGE_ASSISTANT,
                )
                .order_by(ConversationEvent.seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not isinstance(payload, dict):
            return None
        message_id = payload.get("message_id")
        if message_id:
            content = (
                await session.execute(select(Message.content).where(Message.id == message_id))
            ).scalar_one_or_none()
            if content is not None:
                return str(content)
        content = payload.get("content")
        return str(content) if content is not None else None


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


async def read_turn(turn_id: str, user_id: str) -> dict[str, Any] | None:
    """The user's turn *turn_id* as a run: status, times and, once completed, the answer."""
    row = await _turn_row(turn_id, user_id)
    if row is None:
        return None
    answer = None
    if row.status == "completed":
        answer = await turn_answer(row.conversation_id, row.turn_id)
    return {
        "run_id": row.turn_id,
        "kind": "agent",
        "conversation_id": row.conversation_id,
        "status": row.status,
        "answer": answer,
        "error_code": row.error_code,
        "started_at": _iso(row.started_at),
        "ended_at": _iso(row.ended_at),
    }


async def user_message_of_turn(conversation_id: str, turn_id: str) -> str | None:
    """What the user sent in a turn, in full; ``None`` when the log has no message."""
    from fim_one.core.conversation_events import MESSAGE_USER
    from fim_one.db import create_session
    from fim_one.db.models import ConversationEvent, Message

    async with create_session() as session:
        payload = (
            await session.execute(
                select(ConversationEvent.payload)
                .where(
                    ConversationEvent.conversation_id == conversation_id,
                    ConversationEvent.turn_id == turn_id,
                    ConversationEvent.type == MESSAGE_USER,
                )
                .order_by(ConversationEvent.seq.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not isinstance(payload, dict):
            return None
        message_id = payload.get("message_id")
        if message_id:
            content = (
                await session.execute(select(Message.content).where(Message.id == message_id))
            ).scalar_one_or_none()
            if content is not None:
                return str(content)
        content = payload.get("content")
        return str(content) if content is not None else None


# ---------------------------------------------------------------------------
# Workflow runs
# ---------------------------------------------------------------------------


def workflow_mode(caller: Caller, *, mcp: bool = False) -> Any:
    """The run mode of a caller's workflow run: ``api`` (``mcp`` from the MCP
    endpoint) unless the caller is a signed-in session, whose run is
    interactive. A credential added later is therefore held to the rules of
    ``api`` runs (only workflows that are switched on) until it is named here."""
    from fim_one.core.workflow.run_service import RunMode

    if caller.principal.auth == AuthMethod.SESSION:
        return RunMode.INTERACTIVE
    return RunMode.MCP if mcp else RunMode.API


async def run_workflow_to_end(request: Request, started: Any) -> Any:
    """Wait for a workflow run tied to *request*; its outcome.

    For the entries that answer in one piece (a synchronous invoke, an MCP
    tool call). The run is cancelled when the request's client goes away:
    a caller that sends the call again must not find the earlier run still
    executing its steps. The run service ends it as any cancelled run
    (``cancelled``, one terminal state): the engine starts no further
    step, lets the step under way run to its end and, when several steps
    were running side by side, stops the others once the first has ended.
    Nothing here limits the wait; the run's own time limit does
    (``run_service.run_timeout_ms``). Not for trigger keys, whose
    senders drop the connection as a matter of course, nor for a submitted
    run.
    """
    from fim_one.core.workflow.run_service import get_run_service

    waiting = asyncio.ensure_future(started.wait())
    leaving = asyncio.ensure_future(_client_left(request))
    try:
        done, _ = await asyncio.wait({waiting, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if waiting not in done:
            logger.info("Workflow run %s: its caller went away; cancelling it", started.run_id)
            get_run_service().cancel_run(started.run_id, finish_step=True)
        return await waiting
    finally:
        leaving.cancel()
        if not waiting.done():
            # This request's own task is being cancelled.
            get_run_service().cancel_run(started.run_id, finish_step=True)
            waiting.cancel()


def workflow_result(outcome: Any) -> dict[str, Any]:
    """A finished workflow run, as a caller outside the portal is told.

    The stable error code, never the error text: it can name steps and
    quote what a step's database or tool said.
    """
    error_code = None
    if outcome.status not in ("completed", "waiting"):
        error_code = outcome.error_code or "workflow_run_failed"
    return {
        "run_id": outcome.run_id,
        "kind": "workflow",
        "status": outcome.status,
        "outputs": outcome.outputs or None,
        "error_code": error_code,
        "duration_ms": outcome.duration_ms,
    }


async def read_workflow_run(run_id: str, user_id: str) -> dict[str, Any] | None:
    """The user's workflow run *run_id*: status, times, outputs once completed."""
    from fim_one.db import create_session
    from fim_one.db.models.workflow import WorkflowRun

    async with create_session() as session:
        run = (
            await session.execute(
                select(WorkflowRun).where(WorkflowRun.id == run_id, WorkflowRun.user_id == user_id)
            )
        ).scalar_one_or_none()
    if run is None:
        return None
    failed = run.status not in ("completed", "running", "pending", "waiting")
    return {
        "run_id": run.id,
        "kind": "workflow",
        "workflow_id": run.workflow_id,
        "status": run.status,
        "outputs": run.outputs if run.status == "completed" else None,
        "error_code": "workflow_run_failed" if failed and run.status != "cancelled" else None,
        "started_at": _iso(run.started_at),
        "ended_at": _iso(run.completed_at),
        "duration_ms": run.duration_ms,
    }
