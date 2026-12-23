"""Conversation CRUD endpoints with message history."""

from __future__ import annotations

import asyncio
import logging
import os
import math
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.db import get_session, release_session
from fim_one.web.exceptions import AppError
from fim_one.web.auth import get_current_user
from fim_one.core.conversation_events import ended_seqs, load_events
from fim_one.db.models import Agent, ChatTurnRun, Conversation, ConversationEvent, Message, User
from fim_one.web.services import chat_turns
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.services import turn_traces
from fim_one.web.schemas.conversation import (
    BatchDeleteRequest,
    ConversationCreate,
    ConversationDetail,
    ConversationEventResponse,
    ConversationResponse,
    ConversationUpdate,
    MessageResponse,
    normalize_business_ref,
)

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_CONVERSATIONS_DIR = _PROJECT_ROOT.parent / "data" / "sandbox"
_WORKSPACES_DIR = _PROJECT_ROOT.parent / "data" / "workspaces"
_DAG_CHECKPOINTS_DIR = _PROJECT_ROOT.parent / "data" / "dag_checkpoints"
_uploads_base = Path(os.environ.get("UPLOADS_DIR", "uploads"))
_UPLOADS_CONVERSATIONS_DIR = (
    _uploads_base if _uploads_base.is_absolute() else _PROJECT_ROOT / _uploads_base
) / "conversations"
_logger = logging.getLogger(__name__)


def _utc_iso(moment: datetime | None) -> str:
    """*moment* with its offset; SQLite returns UTC times without one, which
    a browser would read as local time."""
    if moment is None:
        return ""
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()


def _conv_to_response(conv: Conversation) -> ConversationResponse:
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        mode=conv.mode,
        agent_id=conv.agent_id,
        status=conv.status,
        starred=conv.starred,
        model_name=conv.model_name,
        total_tokens=conv.total_tokens,
        business_ref=conv.business_ref,
        created_at=_utc_iso(conv.created_at),
        updated_at=conv.updated_at.isoformat() if conv.updated_at else None,
    )


def _business_ref_query(raw: str | None) -> str | None:
    """A ``business_ref`` query parameter in its stored form (blank = none)."""
    try:
        return normalize_business_ref(raw)
    except ValueError as exc:
        raise AppError("invalid_business_ref", status_code=422, detail=str(exc)) from exc


def _owned_list_base(user_id: str, conv_status: str) -> Any:
    """The caller's own conversations shown in the list (builder chats excluded)."""
    return (
        select(Conversation)
        .outerjoin(Agent, Agent.id == Conversation.agent_id)
        .where(
            Conversation.user_id == user_id,
            Conversation.status == conv_status,
            or_(Conversation.agent_id.is_(None), Agent.is_builder == False),  # noqa: E712
        )
    )


def _msg_to_response(msg: Message) -> MessageResponse:
    return MessageResponse(
        id=msg.id,
        role=msg.role,
        content=msg.content,
        message_type=msg.message_type,
        metadata=msg.metadata_,
        created_at=_utc_iso(msg.created_at),
    )


async def _get_owned_conversation(
    conversation_id: str,
    user_id: str,
    db: AsyncSession,
) -> Conversation:
    result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
    )
    conv = result.scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)
    return conv


@router.post("", response_model=ApiResponse)
async def create_conversation(
    body: ConversationCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Resolve model_name: body > agent config > env fallback
    model_name = body.model_name
    if not model_name and body.agent_id:
        result = await db.execute(
            select(Agent.model_config_json).where(Agent.id == body.agent_id)
        )
        model_cfg = result.scalar_one_or_none()
        if model_cfg and isinstance(model_cfg, dict):
            model_name = model_cfg.get("model_name") or model_cfg.get("model")
    if not model_name:
        model_name = os.environ.get("LLM_MODEL", "") or None

    conv = Conversation(
        user_id=current_user.id,
        title=body.title,
        mode=body.mode,
        agent_id=body.agent_id,
        model_name=model_name,
        business_ref=body.business_ref,
    )
    db.add(conv)
    await db.commit()
    result = await db.execute(
        select(Conversation).where(Conversation.id == conv.id)
    )
    conv = result.scalar_one()
    return ApiResponse(data=_conv_to_response(conv).model_dump())


@router.get("", response_model=PaginatedResponse)
async def list_conversations(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    conv_status: str = Query("active", alias="status"),
    q: str | None = Query(None, min_length=1, max_length=200),
    business_ref: str | None = Query(None),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    ref = _business_ref_query(business_ref)
    base = _owned_list_base(current_user.id, conv_status)
    if ref is not None:
        base = base.where(Conversation.business_ref == ref)

    if q:
        # EXISTS rather than a join + DISTINCT: DISTINCT over the whole row
        # fails on PostgreSQL, which has no equality for the JSON ``kb_ids``.
        message_matches = (
            select(Message.id)
            .where(
                Message.conversation_id == Conversation.id,
                Message.content.icontains(q, autoescape=True),
            )
            .exists()
        )
        title_matches = Conversation.title.icontains(q, autoescape=True)
        base = base.where(or_(title_matches, message_matches))

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(Conversation.starred.desc(), Conversation.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    conversations = result.scalars().all()

    return PaginatedResponse(
        items=[_conv_to_response(c).model_dump() for c in conversations],
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.get("/latest", response_model=ApiResponse)
async def latest_conversation_for_ref(
    business_ref: str = Query(...),
    conv_status: str = Query("active", alias="status"),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The caller's most recently active conversation for *business_ref*.

    ``data`` is ``null`` when the caller has none, so a host system can
    resume it or start a new one carrying the reference. Activity is the
    newest message, or the creation time of a conversation without any.
    Only the caller's own conversations are considered.
    """
    ref = _business_ref_query(business_ref)
    if ref is None:
        raise AppError(
            "invalid_business_ref", status_code=422, detail="business_ref is required"
        )
    last_message = (
        select(func.max(Message.created_at))
        .where(Message.conversation_id == Conversation.id)
        .correlate(Conversation)
        .scalar_subquery()
    )
    result = await db.execute(
        _owned_list_base(current_user.id, conv_status)
        .where(Conversation.business_ref == ref)
        .order_by(
            func.coalesce(last_message, Conversation.created_at).desc(),
            Conversation.created_at.desc(),
            Conversation.id.desc(),
        )
        .limit(1)
    )
    conv = result.scalars().first()
    return ApiResponse(data=_conv_to_response(conv).model_dump() if conv else None)


@router.delete("/batch", response_model=ApiResponse)
async def batch_delete_conversations(
    body: BatchDeleteRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    result = await db.execute(
        select(Conversation)
        .options(selectinload(Conversation.messages))
        .where(
            Conversation.id.in_(body.ids),
            Conversation.user_id == current_user.id,
        )
    )
    conversations = result.scalars().all()
    count = 0
    await db.execute(
        delete(ConversationEvent).where(
            ConversationEvent.conversation_id.in_([conv.id for conv in conversations])
        )
    )
    await db.execute(
        delete(ChatTurnRun).where(
            ChatTurnRun.conversation_id.in_([conv.id for conv in conversations])
        )
    )
    for conv in conversations:
        await db.delete(conv)
        sandbox_dir = _CONVERSATIONS_DIR / conv.id
        if sandbox_dir.exists():
            await asyncio.to_thread(shutil.rmtree, sandbox_dir, True)
            _logger.info("Removed sandbox dir for conversation %s", conv.id)
        uploads_dir = _UPLOADS_CONVERSATIONS_DIR / conv.id
        if uploads_dir.exists():
            await asyncio.to_thread(shutil.rmtree, uploads_dir, True)
            _logger.info("Removed uploads dir for conversation %s", conv.id)
        workspace_dir = _WORKSPACES_DIR / conv.id
        if workspace_dir.exists():
            await asyncio.to_thread(shutil.rmtree, workspace_dir, True)
            _logger.info("Removed workspace dir for conversation %s", conv.id)
        await asyncio.to_thread(
            (_DAG_CHECKPOINTS_DIR / f"{conv.id}.json").unlink, missing_ok=True
        )
        count += 1
    await db.commit()
    # A turn still running in one of them stops (one in another process
    # stops at its next heartbeat, when it finds its record gone).
    chat_turns.stop_local_turns_of([conv.id for conv in conversations])
    return ApiResponse(data={"deleted": count})


@router.get("/{conversation_id}", response_model=ApiResponse)
async def get_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    result = await db.execute(
        select(Conversation)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == current_user.id,
        )
        .options(selectinload(Conversation.messages))
    )
    conv = result.scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)

    messages_sorted = sorted(conv.messages, key=lambda m: m.created_at)
    detail = ConversationDetail(
        id=conv.id,
        title=conv.title,
        mode=conv.mode,
        agent_id=conv.agent_id,
        status=conv.status,
        starred=conv.starred,
        model_name=conv.model_name,
        total_tokens=conv.total_tokens,
        business_ref=conv.business_ref,
        created_at=_utc_iso(conv.created_at),
        updated_at=conv.updated_at.isoformat() if conv.updated_at else None,
        messages=[_msg_to_response(m) for m in messages_sorted],
    )
    return ApiResponse(data=detail.model_dump())


# Most events one read of the log returns.
_EVENTS_PAGE_MAX = 500
# The largest value the ``seq`` column holds; a larger ``after_seq`` is
# refused instead of being handed to the database.
_SEQ_MAX = 2**31 - 1


@router.get("/{conversation_id}/events", response_model=ApiResponse)
async def list_conversation_events(
    conversation_id: str,
    after_seq: int = Query(0, ge=0, le=_SEQ_MAX),
    limit: int = Query(200, ge=1, le=_EVENTS_PAGE_MAX),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The conversation's event log after *after_seq*, oldest first.

    For its owner only. A client that lost its stream asks again with the
    last ``seq`` it saw; ``has_more`` says whether to ask once more with
    ``next_after_seq``.
    """
    await _get_owned_conversation(conversation_id, current_user.id, db)
    # One more than asked for, to know whether anything follows.
    rows = await load_events(db, conversation_id, after_seq=after_seq, limit=limit + 1)
    has_more = len(rows) > limit
    rows = rows[:limit]
    # A turn's events written after its ``turn.ended`` (by a process that
    # had not yet learned the turn was closed elsewhere) are left out; the
    # page still advances past them.
    ended = await ended_seqs(
        db,
        conversation_id,
        {row.turn_id for row in rows if row.turn_id},
        up_to=rows[-1].seq if rows else None,
    )
    shown = [
        row for row in rows if not (row.turn_id in ended and row.seq > ended[row.turn_id])
    ]
    events = [
        ConversationEventResponse(
            seq=row.seq,
            type=row.type,
            turn_id=row.turn_id,
            payload=row.payload if isinstance(row.payload, dict) else None,
            truncated=bool(row.truncated),
            created_at=_utc_iso(row.created_at),
        ).model_dump()
        for row in shown
    ]
    return ApiResponse(
        data={
            "events": events,
            "next_after_seq": rows[-1].seq if rows else after_seq,
            "has_more": has_more,
        }
    )


# Most turns one read of a conversation's turn list returns.
_TURNS_PAGE_MAX = 200


@router.get("/{conversation_id}/turns", response_model=ApiResponse)
async def list_conversation_turns(
    conversation_id: str,
    limit: int = Query(100, ge=1, le=_TURNS_PAGE_MAX),
    message_id: str | None = Query(None, max_length=64, pattern=r"^[^\x00]*$"),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The conversation's turns, newest first, each with its counts and tokens.

    For its owner only, as the event log is. ``message_ids`` are the
    assistant messages the turn wrote; ``message_id`` lists only the turn
    that wrote that message (none when no turn of the log did), however
    long ago it was.
    """
    if "\x00" in conversation_id:
        raise AppError("conversation_not_found", status_code=404)
    await _get_owned_conversation(conversation_id, current_user.id, db)
    if message_id is not None:
        turn_id = await turn_traces.turn_of_message(db, conversation_id, message_id)
        if turn_id is None:
            return ApiResponse(data={"items": [], "total": 0, "has_more": False})
        found = await turn_traces.list_turns(
            db,
            turn_traces.TurnFilter(conversation_id=conversation_id, turn_id=turn_id),
            offset=0,
            limit=1,
        )
    else:
        found = await turn_traces.list_turns(
            db, turn_traces.TurnFilter(conversation_id=conversation_id), offset=0, limit=limit
        )
    messages = await turn_traces.assistant_messages(db, [i["turn_id"] for i in found.items])
    for item in found.items:
        item["message_ids"] = messages.get(item["turn_id"], [])
    return ApiResponse(
        data={"items": found.items, "total": found.total, "has_more": found.total > limit}
    )


@router.get("/{conversation_id}/turns/{turn_id}", response_model=ApiResponse)
async def get_conversation_turn_trace(
    conversation_id: str,
    turn_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """One turn as a tree of timed steps, with the previews the event log holds.

    For the conversation's owner only.
    """
    if "\x00" in conversation_id or "\x00" in turn_id:
        raise AppError("turn_not_found", status_code=404)
    await _get_owned_conversation(conversation_id, current_user.id, db)
    trace = await turn_traces.load_turn_trace(db, conversation_id, turn_id, with_content=True)
    if trace is None:
        raise AppError("turn_not_found", status_code=404)
    return ApiResponse(data=trace)


@router.get("/{conversation_id}/active-turn", response_model=ApiResponse)
async def get_active_turn(
    conversation_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Whether a turn of the conversation is running now, and which.

    For its owner only. A client that comes back to the conversation
    follows a running turn with ``POST /api/chat/resume`` and its
    ``turn_id``; what the turn logged so far is also in ``/events``.
    """
    await _get_owned_conversation(conversation_id, current_user.id, db)
    # The turn's record is read on a session of its own: this one gives its
    # connection back first, so the request never waits for a second
    # connection while holding one.
    await release_session(db)
    record = await chat_turns.active_turn(conversation_id, current_user.id)
    return ApiResponse(
        data={"running": record is not None, "turn": record.as_dict() if record else None}
    )


@router.patch("/{conversation_id}", response_model=ApiResponse)
async def update_conversation(
    conversation_id: str,
    body: ConversationUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    conv = await _get_owned_conversation(conversation_id, current_user.id, db)

    if body.title is not None:
        conv.title = body.title
    if body.status is not None:
        conv.status = body.status
    if body.starred is not None:
        conv.starred = body.starred
    if "business_ref" in body.model_fields_set:
        conv.business_ref = body.business_ref

    await db.commit()
    result = await db.execute(
        select(Conversation).where(Conversation.id == conv.id)
    )
    conv = result.scalar_one()
    return ApiResponse(data=_conv_to_response(conv).model_dump())


@router.delete("/{conversation_id}", response_model=ApiResponse)
async def delete_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Load with messages for ORM cascade delete
    result = await db.execute(
        select(Conversation)
        .options(selectinload(Conversation.messages))
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == current_user.id,
        )
    )
    conv = result.scalar_one_or_none()
    if conv is None:
        raise AppError("conversation_not_found", status_code=404)
    # The event log goes with the conversation (not left to the FK cascade,
    # which a database that does not enforce foreign keys skips).
    await db.execute(
        delete(ConversationEvent).where(ConversationEvent.conversation_id == conversation_id)
    )
    await db.execute(delete(ChatTurnRun).where(ChatTurnRun.conversation_id == conversation_id))
    await db.delete(conv)
    await db.commit()
    chat_turns.stop_local_turns_of([conversation_id])

    # Clean up per-conversation sandbox directory (workspace, sandbox, exec).
    sandbox_dir = _CONVERSATIONS_DIR / conversation_id
    if sandbox_dir.exists():
        await asyncio.to_thread(shutil.rmtree, sandbox_dir, True)
        _logger.info("Removed sandbox dir for conversation %s", conversation_id)

    # Clean up per-conversation uploads directory (generated images, etc.).
    uploads_dir = _UPLOADS_CONVERSATIONS_DIR / conversation_id
    if uploads_dir.exists():
        await asyncio.to_thread(shutil.rmtree, uploads_dir, True)
        _logger.info("Removed uploads dir for conversation %s", conversation_id)

    # Clean up the agent workspace (offloaded tool outputs, transcripts)
    # and any leftover DAG checkpoint for this conversation.
    workspace_dir = _WORKSPACES_DIR / conversation_id
    if workspace_dir.exists():
        await asyncio.to_thread(shutil.rmtree, workspace_dir, True)
        _logger.info("Removed workspace dir for conversation %s", conversation_id)
    await asyncio.to_thread(
        (_DAG_CHECKPOINTS_DIR / f"{conversation_id}.json").unlink, missing_ok=True
    )

    return ApiResponse(data={"deleted": conversation_id})
