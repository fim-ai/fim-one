"""Knowledge Base CRUD endpoints with document upload and retrieval."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fim_one.core.assembly.errors import TOKEN_QUOTA_EXCEEDED, AssemblyRefusal
from fim_one.core.assembly.principal import provisional_principal
from fim_one.core.assembly.quota import check_quota
from fim_one.core.audit import actions
from fim_one.core.security import ResponseTooLarge
from fim_one.core.model.usage import current_meter
from fim_one.db import get_session, release_session
from fim_one.core.utils import spawn_background
from fim_one.web.audit_events import record_resource, record_resource_change, snapshot
from fim_one.web.auth import get_current_user
from fim_one.web.services.quota_enforcer import get_metered_user
from fim_one.web.exceptions import AppError
from fim_one.web.deps import get_embedding, get_kb_manager
from fim_one.db.models import KBDocument, KBOverview, KnowledgeBase, User
from fim_one.rag import overview as kb_overview
from fim_one.rag.document_access import normalize_scope, scope_entries, unknown_scope_entries
from fim_one.rag.retrieval_log import MAX_WINDOW_DAYS, retrieval_stats
from fim_one.web.schemas.common import ApiResponse, PaginatedResponse
from fim_one.web.schemas.knowledge_base import (
    ChunkResponse,
    ChunkUpdate,
    DocumentCreate,
    ImportUrlsRequest,
    ImportUrlsResponse,
    KBCreate,
    KBDocumentAccessScope,
    KBDocumentResponse,
    KBResponse,
    KBRetrieveRequest,
    KBRetrieveResponse,
    KBUpdate,
    UrlImportResult,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/knowledge-bases", tags=["knowledge-bases"])

_UPLOADS_DIR = Path("uploads") / "kb"
_MAX_FILE_SIZE = int(os.environ.get("MAX_UPLOAD_SIZE_MB", "50")) * 1024 * 1024


def _file_too_large_detail() -> str:
    """What an upload, or a URL import, over :data:`_MAX_FILE_SIZE` is told."""
    return f"File exceeds the {_MAX_FILE_SIZE // (1024 * 1024)} MB limit"
_SUPPORTED_EXTENSIONS = {
    ".pdf", ".docx", ".md", ".markdown", ".html", ".htm", ".csv", ".txt",
    ".xlsx", ".xls", ".pptx",
}


# ── Helpers ──────────────────────────────────────────────────────


def _kb_to_response(kb: KnowledgeBase) -> KBResponse:
    return KBResponse(
        id=kb.id,
        user_id=kb.user_id or "",
        name=kb.name,
        description=kb.description,
        chunk_strategy=kb.chunk_strategy,
        chunk_size=kb.chunk_size,
        chunk_overlap=kb.chunk_overlap,
        retrieval_mode=kb.retrieval_mode,
        document_count=kb.document_count,
        total_chunks=kb.total_chunks,
        status=kb.status,
        is_active=getattr(kb, "is_active", True),
        visibility=getattr(kb, "visibility", "personal"),
        org_id=getattr(kb, "org_id", None),
        publish_status=getattr(kb, "publish_status", None),
        reviewed_by=getattr(kb, "reviewed_by", None),
        reviewed_at=(
            kb.reviewed_at.isoformat() if kb.reviewed_at else None
        ),
        review_note=getattr(kb, "review_note", None),
        created_at=kb.created_at.isoformat() if kb.created_at else "",
        updated_at=kb.updated_at.isoformat() if kb.updated_at else None,
    )


def _doc_to_response(doc: KBDocument) -> KBDocumentResponse:
    return KBDocumentResponse(
        id=doc.id,
        kb_id=doc.kb_id,
        filename=doc.filename,
        file_size=doc.file_size,
        file_type=doc.file_type,
        chunk_count=doc.chunk_count,
        status=doc.status,
        error_message=doc.failure_message,
        vision_notice=doc.vision_notice,
        access_scope=_scope_response(doc.access_scope),
        created_at=doc.created_at.isoformat() if doc.created_at else "",
    )


def _scope_response(scope: Any) -> KBDocumentAccessScope | None:
    entries = scope_entries(scope)
    if entries is None:
        return None
    return KBDocumentAccessScope(unit_ids=entries[0], user_ids=entries[1])


def _scope_summary(scope: Any) -> dict[str, Any]:
    """What an audit record shows of a scope: limited or not, and the ids."""
    entries = scope_entries(scope)
    if entries is None:
        return {"limited": False, "unit_ids": None, "user_ids": None}
    return {
        "limited": True,
        "unit_ids": ", ".join(entries[0]) or None,
        "user_ids": ", ".join(entries[1]) or None,
    }


async def _get_owned_kb(
    kb_id: str, user_id: str, db: AsyncSession
) -> KnowledgeBase:
    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id, KnowledgeBase.user_id == user_id
        )
    )
    kb = result.scalar_one_or_none()
    if kb is None:
        raise AppError("kb_not_found", status_code=404)
    return kb


# ── KB CRUD ──────────────────────────────────────────────────────


# What an audit record compares of a knowledge base: whether it is on. Its
# documents and settings are content.
KB_AUDITED_FIELDS = ("is_active",)


@router.post("", response_model=ApiResponse)
async def create_kb(
    body: KBCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = KnowledgeBase(
        user_id=current_user.id,
        name=body.name,
        description=body.description,
        chunk_strategy=body.chunk_strategy,
        chunk_size=body.chunk_size,
        chunk_overlap=body.chunk_overlap,
        retrieval_mode=body.retrieval_mode,
        status="active",
    )
    db.add(kb)
    await record_resource(db, current_user, actions.KB_CREATE, "kb", kb)
    await db.commit()
    result = await db.execute(
        select(KnowledgeBase).where(KnowledgeBase.id == kb.id)
    )
    kb = result.scalar_one()
    return ApiResponse(data=_kb_to_response(kb).model_dump())


@router.get("", response_model=PaginatedResponse)
async def list_kbs(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    # Knowledge bases are not shareable: the list is owned-only.
    base = select(KnowledgeBase).where(
        KnowledgeBase.user_id == current_user.id
    )

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(KnowledgeBase.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    kbs = result.scalars().all()

    items = [_kb_to_response(k).model_dump() for k in kbs]

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.get("/{kb_id}", response_model=ApiResponse)
async def get_kb(
    kb_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = await _get_owned_kb(kb_id, current_user.id, db)
    return ApiResponse(data=_kb_to_response(kb).model_dump())


@router.put("/{kb_id}", response_model=ApiResponse)
async def update_kb(
    kb_id: str,
    body: KBUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = await _get_owned_kb(kb_id, current_user.id, db)
    before = snapshot(kb, KB_AUDITED_FIELDS)
    update_data = body.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(kb, field, value)

    await record_resource_change(db, current_user, actions.KB_UPDATE, "kb", kb, before)
    await db.commit()
    result = await db.execute(
        select(KnowledgeBase).where(KnowledgeBase.id == kb.id)
    )
    kb = result.scalar_one()
    return ApiResponse(data=_kb_to_response(kb).model_dump())


@router.delete("/{kb_id}", response_model=ApiResponse)
async def delete_kb(
    kb_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    # Load with documents for ORM cascade delete
    result = await db.execute(
        select(KnowledgeBase)
        .options(selectinload(KnowledgeBase.documents))
        .where(KnowledgeBase.id == kb_id, KnowledgeBase.user_id == current_user.id)
    )
    kb = result.scalar_one_or_none()
    if kb is None:
        raise AppError("kb_not_found", status_code=404)
    # Delete vectors
    try:
        manager = get_kb_manager()
        await manager.delete_kb(kb_id=kb_id, user_id=current_user.id)
    except Exception:
        logger.warning("Failed to delete vector data for KB %s", kb_id, exc_info=True)
    # Delete uploaded files from disk
    try:
        upload_dir = _UPLOADS_DIR / kb_id
        if upload_dir.exists():
            shutil.rmtree(upload_dir)
    except Exception:
        logger.warning("Failed to delete upload directory for KB %s", kb_id, exc_info=True)
    # Delete DB records (cascade deletes documents)
    from fim_one.web.api.market import purge_resource_subscriptions

    await purge_resource_subscriptions(
        db, resource_type="knowledge_base", resource_id=kb_id
    )
    await record_resource(db, current_user, actions.KB_DELETE, "kb", kb)
    await db.delete(kb)
    await db.commit()
    return ApiResponse(data={"deleted": kb_id})


# Knowledge bases are not shareable (Reduce Feature): the publish /
# resubmit / unpublish endpoints were removed and all previously shared
# KBs were recalled to personal (migration f7h9j1l3n567). A KB reaches
# other users only by being bound to a shared Agent, which delegates the
# owner's content at run time (access-checked against the agent owner's
# visibility).


# ── Documents ────────────────────────────────────────────────────


@router.get("/{kb_id}/documents", response_model=PaginatedResponse)
async def list_documents(
    kb_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    await _get_owned_kb(kb_id, current_user.id, db)  # ownership check

    base = select(KBDocument).where(KBDocument.kb_id == kb_id)

    count_result = await db.execute(
        select(func.count()).select_from(base.subquery())
    )
    total = count_result.scalar_one()

    result = await db.execute(
        base.order_by(KBDocument.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    docs = result.scalars().all()

    return PaginatedResponse(
        items=[_doc_to_response(d).model_dump() for d in docs],
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.post("/{kb_id}/documents", response_model=ApiResponse)
async def upload_document(
    kb_id: str,
    file: UploadFile = File(...),  # noqa: B008
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = await _get_owned_kb(kb_id, current_user.id, db)

    # Validate extension
    filename = file.filename or "unknown"
    ext = Path(filename).suffix.lower()
    if ext not in _SUPPORTED_EXTENSIONS:
        raise AppError(
            "unsupported_document_type",
            status_code=422,
            detail=f"Unsupported document type: {ext}",
            detail_args={"ext": ext},
        )

    # Save file — sanitize filename to prevent path traversal
    safe_name = Path(filename).name
    stored_name = f"{uuid4().hex[:8]}_{safe_name}"
    upload_dir = _UPLOADS_DIR / kb_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    file_path = upload_dir / stored_name
    if not file_path.resolve().is_relative_to(upload_dir.resolve()):
        raise AppError(
            "invalid_filename",
            status_code=422,
            detail="Invalid filename",
        )
    content = await file.read()
    if len(content) > _MAX_FILE_SIZE:
        max_mb = _MAX_FILE_SIZE // (1024 * 1024)
        raise AppError(
            "file_too_large",
            status_code=413,
            detail=_file_too_large_detail(),
            detail_args={"max_mb": max_mb},
        )
    file_path.write_bytes(content)

    # Create document record
    doc = KBDocument(
        kb_id=kb_id,
        filename=filename,
        file_path=str(file_path),
        file_size=len(content),
        file_type=ext.lstrip("."),
        status="processing",
    )
    db.add(doc)
    await db.commit()
    result = await db.execute(
        select(KBDocument).where(KBDocument.id == doc.id)
    )
    doc = result.scalar_one()

    # Background ingest
    spawn_background(
        _ingest_document(
            doc_id=doc.id,
            kb_id=kb_id,
            user_id=current_user.id,
            file_path=file_path,
            chunk_strategy=kb.chunk_strategy,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
        )
    )

    return ApiResponse(data=_doc_to_response(doc).model_dump())


async def _ingest_document(
    *,
    doc_id: str,
    kb_id: str,
    user_id: str,
    file_path: Path,
    chunk_strategy: str,
    chunk_size: int,
    chunk_overlap: int,
) -> None:
    """Background task: load → chunk → embed → store, then update DB.

    Resolves a vision-capable LLM from the workspace default (no agent
    context here — we pass ``agent_cfg=None`` so the resolver walks the
    active ModelGroup / ENV chain) and threads it through to
    :meth:`KnowledgeBaseManager.ingest_file`. MarkItDown-backed loaders
    use the LLM for OCR on embedded images and scanned PDF pages via the
    ``markitdown-ocr`` plugin. If no vision-capable model is available
    the loaders gracefully fall back to text-only extraction — zero
    regression vs. the pre-OCR behavior.
    """
    from fim_one.core.usage.meter import UsageScope, metered
    from fim_one.web.services.quota_enforcer import resource_org_id

    # The loaders may ask a vision model to read images and scanned pages:
    # that is recorded against whoever added the document, with the
    # knowledge base's organization.
    async with metered(
        UsageScope(
            user_id=user_id,
            org_id=await resource_org_id({"kb_id": kb_id}),
            source_type="endpoint",
            source_id=kb_id,
            entry="kb_ingest",
        )
    ):
        await _ingest_document_metered(
            doc_id=doc_id,
            kb_id=kb_id,
            user_id=user_id,
            file_path=file_path,
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )


async def _vision_refusal(user_id: str, file_path: Path) -> str | None:
    """Why the user's plan and quota do not cover the vision model reading the document.

    The chat turn's check (``check_quota``): refused when access is sold by
    plan and the user has none, when the quota is used up, and when either
    cannot be read. ``None`` when the check passes.
    """
    from fim_one.core.assembly.errors import AssemblyRefusal
    from fim_one.core.assembly.principal import provisional_principal
    from fim_one.core.assembly.quota import check_quota

    try:
        await check_quota(provisional_principal(user_id))
    except AssemblyRefusal as refusal:
        logger.info(
            "KB ingest of %s for user %s reads it without the vision model (%s)",
            file_path,
            user_id,
            refusal.error_code,
        )
        return refusal.error_code
    return None


async def _resolve_vision_llm(file_path: Path) -> Any:
    """The vision model MarkItDown would use for this document, or ``None``.

    Best-effort: a failure here must not block ingestion; the loaders
    degrade to text-only.
    """
    from fim_one.db import create_session
    from fim_one.rag.loaders import uses_vision

    if not uses_vision(file_path.suffix):
        return None
    try:
        from fim_one.web.api.chat import _build_markitdown_vision_deps

        async with create_session() as _vision_db:
            return await _build_markitdown_vision_deps(None, _vision_db)
    except Exception:
        logger.warning(
            "Failed to resolve vision LLM for KB ingest of %s; "
            "continuing in text-only mode",
            file_path,
            exc_info=True,
        )
        return None


async def _ingest_document_metered(
    *,
    doc_id: str,
    kb_id: str,
    user_id: str,
    file_path: Path,
    chunk_strategy: str,
    chunk_size: int,
    chunk_overlap: int,
) -> None:
    from fim_one.db import create_session

    # The vision model's tokens count against the user's quota, so a user
    # the quota check would refuse a model call gets the text-only reading
    # instead: the document is still added, and it records why so the
    # user can be told. Only asked when a vision model would be used.
    vision_llm = await _resolve_vision_llm(file_path)
    vision_refusal: str | None = None
    if vision_llm is not None:
        vision_refusal = await _vision_refusal(user_id, file_path)
        if vision_refusal is not None:
            vision_llm = None

    try:
        manager = get_kb_manager()
        chunk_count, content_hash = await manager.ingest_file(
            file_path,
            kb_id=kb_id,
            user_id=user_id,
            document_id=doc_id,
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            vision_llm=vision_llm,
        )

        db = create_session()
        try:
            result = await db.execute(
                select(KBDocument).where(KBDocument.id == doc_id)
            )
            doc = result.scalar_one_or_none()
            if doc:
                doc.chunk_count = chunk_count
                doc.content_hash = content_hash
                doc.status = "ready"
                doc.mark_vision_skipped(vision_refusal)
                await db.commit()

            # Update KB counters
            kb_result = await db.execute(
                select(KnowledgeBase).where(KnowledgeBase.id == kb_id)
            )
            kb = kb_result.scalar_one_or_none()
            if kb:
                count_result = await db.execute(
                    select(func.count()).where(KBDocument.kb_id == kb_id)
                )
                kb.document_count = count_result.scalar_one()
                sum_result = await db.execute(
                    select(func.coalesce(func.sum(KBDocument.chunk_count), 0)).where(
                        KBDocument.kb_id == kb_id
                    )
                )
                kb.total_chunks = sum_result.scalar_one()
                await db.commit()
        finally:
            await db.close()

        logger.info("Document %s ingested: %d chunks", doc_id, chunk_count)

    except Exception as exc:
        logger.error("Ingest failed for document %s: %s", doc_id, exc, exc_info=True)
        try:
            db = create_session()
            try:
                result = await db.execute(
                    select(KBDocument).where(KBDocument.id == doc_id)
                )
                doc = result.scalar_one_or_none()
                if doc:
                    doc.status = "failed"
                    doc.error_message = str(exc)[:500]
                    await db.commit()
            finally:
                await db.close()
        except Exception:
            logger.error("Failed to update document status", exc_info=True)


@router.delete("/{kb_id}/documents/{doc_id}", response_model=ApiResponse)
async def delete_document(
    kb_id: str,
    doc_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = await _get_owned_kb(kb_id, current_user.id, db)

    result = await db.execute(
        select(KBDocument).where(KBDocument.id == doc_id, KBDocument.kb_id == kb_id)
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError("document_not_found", status_code=404)

    # Delete vectors
    try:
        manager = get_kb_manager()
        await manager.delete_document(
            kb_id=kb_id, user_id=current_user.id, document_id=doc_id
        )
    except Exception:
        logger.warning("Failed to delete vectors for doc %s", doc_id, exc_info=True)

    # Delete uploaded file from disk
    try:
        file_path = Path(doc.file_path)
        file_path.unlink(missing_ok=True)
        # Remove parent directory if now empty
        parent = file_path.parent
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except Exception:
        logger.warning("Failed to delete file for doc %s", doc_id, exc_info=True)

    # Delete DB record and update counters
    await db.delete(doc)
    kb.document_count = max(0, kb.document_count - 1)
    kb.total_chunks = max(0, kb.total_chunks - (doc.chunk_count or 0))
    await db.commit()

    return ApiResponse(data={"deleted": doc_id})


@router.post("/{kb_id}/documents/{doc_id}/retry", response_model=ApiResponse)
async def retry_document(
    kb_id: str,
    doc_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Retry ingestion for a failed document."""
    kb = await _get_owned_kb(kb_id, current_user.id, db)

    result = await db.execute(
        select(KBDocument).where(KBDocument.id == doc_id, KBDocument.kb_id == kb_id)
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError("document_not_found", status_code=404)

    # A document read without the vision model can be read again once the
    # quota allows it.
    if doc.status != "failed" and doc.vision_notice is None:
        raise AppError(
            "document_not_failed",
            detail=(
                "Only failed documents, or documents read without image recognition, "
                f"can be retried (current status: {doc.status})"
            ),
            detail_args={"status": doc.status},
        )

    # Verify the source file still exists on disk
    file_path = Path(doc.file_path)
    if not file_path.exists():
        raise AppError("source_file_missing")

    # Clean up any partial chunks left by the previous attempt
    try:
        manager = get_kb_manager()
        await manager.delete_document(
            kb_id=kb_id, user_id=current_user.id, document_id=doc_id
        )
    except Exception:
        logger.warning("Failed to clean partial chunks for doc %s", doc_id, exc_info=True)

    # Reset document status for re-processing
    doc.status = "processing"
    doc.error_message = None
    doc.chunk_count = 0
    await db.commit()

    # Launch background ingestion (same as upload flow)
    spawn_background(
        _ingest_document(
            doc_id=doc.id,
            kb_id=kb_id,
            user_id=current_user.id,
            file_path=file_path,
            chunk_strategy=kb.chunk_strategy,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
        )
    )

    return ApiResponse(data={"status": "processing"})


# ── Document Create (Markdown) ───────────────────────────────────


@router.post("/{kb_id}/documents/create", response_model=ApiResponse)
async def create_document(
    kb_id: str,
    body: DocumentCreate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Create a new markdown document by writing content to disk and ingesting."""
    kb = await _get_owned_kb(kb_id, current_user.id, db)

    # Check for filename collision
    upload_dir = _UPLOADS_DIR / kb_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    file_path = upload_dir / body.filename
    if file_path.exists():
        raise AppError(
            "document_filename_conflict",
            status_code=409,
            detail=f"File '{body.filename}' already exists in this knowledge base",
            detail_args={"filename": body.filename},
        )

    # Write file to disk
    content_bytes = body.content.encode("utf-8")
    file_path.write_bytes(content_bytes)

    # Create document record
    doc = KBDocument(
        kb_id=kb_id,
        filename=body.filename,
        file_path=str(file_path),
        file_size=len(content_bytes),
        file_type="md",
        status="processing",
    )
    db.add(doc)
    await db.commit()
    result = await db.execute(
        select(KBDocument).where(KBDocument.id == doc.id)
    )
    doc = result.scalar_one()

    # Background ingest (reuse existing pipeline)
    spawn_background(
        _ingest_document(
            doc_id=doc.id,
            kb_id=kb_id,
            user_id=current_user.id,
            file_path=file_path,
            chunk_strategy=kb.chunk_strategy,
            chunk_size=kb.chunk_size,
            chunk_overlap=kb.chunk_overlap,
        )
    )

    return ApiResponse(data=_doc_to_response(doc).model_dump())


# ── URL Import ───────────────────────────────────────────────────


@router.post("/{kb_id}/import-urls", response_model=ApiResponse)
async def import_urls(
    kb_id: str,
    body: ImportUrlsRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Fetch URLs via Jina Reader or direct download, then ingest each as a document."""
    from fim_one.rag.url_importer import resolve_url, get_jina_api_key

    kb = await _get_owned_kb(kb_id, current_user.id, db)

    try:
        jina_api_key = get_jina_api_key()
    except ValueError as exc:
        raise AppError(
            "jina_api_key_missing",
            status_code=503,
            detail=str(exc),
        ) from exc

    # Deduplicate while preserving order
    seen: set[str] = set()
    urls = [u for u in body.urls if u and not (u in seen or seen.add(u))]  # type: ignore[func-returns-value]

    results: list[UrlImportResult] = []
    upload_dir = _UPLOADS_DIR / kb_id
    upload_dir.mkdir(parents=True, exist_ok=True)

    for url in urls:
        # Resolve URL — direct file download or Jina markdown fetch
        try:
            # Read no further than an upload may be long.
            fetched = await resolve_url(url, jina_api_key, max_bytes=_MAX_FILE_SIZE)
        except ResponseTooLarge:
            results.append(UrlImportResult(url=url, status="failed", error=_file_too_large_detail()))
            continue
        except Exception as exc:
            logger.warning("URL fetch failed for %s: %s", url, exc)
            results.append(UrlImportResult(url=url, status="failed", error=str(exc)[:300]))
            continue

        if fetched["mode"] == "file":
            ext: str = fetched["ext"]
            base_name: str = fetched["filename"]
            # Collision-avoidance loop for file downloads
            counter = 0
            while True:
                candidate = upload_dir / (
                    f"{Path(base_name).stem}_{counter}{ext}" if counter else base_name
                )
                if not candidate.exists():
                    break
                counter += 1
            file_path = candidate
            file_bytes: bytes = fetched["file_bytes"]
            file_path.write_bytes(file_bytes)
            file_type = ext.lstrip(".")

            # Create DB record
            doc = KBDocument(
                kb_id=kb_id,
                filename=file_path.name,
                file_path=str(file_path),
                file_size=len(file_bytes),
                file_type=file_type,
                status="processing",
            )
            db.add(doc)
            await db.commit()
            result_row = await db.execute(select(KBDocument).where(KBDocument.id == doc.id))
            doc = result_row.scalar_one()

        else:
            # mode == "markdown"
            content: str = fetched["content"]
            if not content.strip():
                results.append(UrlImportResult(url=url, status="failed", error="Empty content returned"))
                continue

            # Build a safe filename from the title
            title: str = fetched["title"]
            safe_title = "".join(c if c.isalnum() or c in " -_." else "_" for c in title)[:80].strip() or "document"
            filename = f"{safe_title}.md"
            # Avoid collisions
            file_path = upload_dir / filename
            stem, counter = safe_title, 1
            while file_path.exists():
                counter += 1
                filename = f"{stem}_{counter}.md"
                file_path = upload_dir / filename

            # Prepend source URL as metadata comment
            md_content = f"<!-- source: {url} -->\n\n# {title}\n\n{content}"
            content_bytes = md_content.encode("utf-8")
            if len(content_bytes) > _MAX_FILE_SIZE:
                results.append(
                    UrlImportResult(url=url, status="failed", error=_file_too_large_detail())
                )
                continue
            file_path.write_bytes(content_bytes)

            # Create DB record
            doc = KBDocument(
                kb_id=kb_id,
                filename=filename,
                file_path=str(file_path),
                file_size=len(content_bytes),
                file_type="md",
                status="processing",
            )
            db.add(doc)
            await db.commit()
            result_row = await db.execute(select(KBDocument).where(KBDocument.id == doc.id))
            doc = result_row.scalar_one()

        # Background ingest (identical to file upload — handles PDF/DOCX/md via loader_for_extension)
        spawn_background(
            _ingest_document(
                doc_id=doc.id,
                kb_id=kb_id,
                user_id=current_user.id,
                file_path=file_path,
                chunk_strategy=kb.chunk_strategy,
                chunk_size=kb.chunk_size,
                chunk_overlap=kb.chunk_overlap,
            )
        )

        results.append(UrlImportResult(url=url, status="success", doc_id=doc.id))
        logger.info("URL %s queued for ingest as doc %s", url, doc.id)

    response = ImportUrlsResponse(results=results)
    return ApiResponse(data=response.model_dump())


# ── Chunk CRUD ────────────────────────────────────────────────────


async def _get_owned_doc(
    kb_id: str, doc_id: str, user_id: str, db: AsyncSession
) -> tuple[KnowledgeBase, KBDocument]:
    """Fetch KB and document with ownership and status checks."""
    kb = await _get_owned_kb(kb_id, user_id, db)
    result = await db.execute(
        select(KBDocument).where(
            KBDocument.id == doc_id, KBDocument.kb_id == kb_id
        )
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError("document_not_found", status_code=404)
    return kb, doc


async def _owned_document(kb_id: str, doc_id: str, user_id: str, db: AsyncSession) -> tuple[KnowledgeBase, KBDocument]:
    kb = await _get_owned_kb(kb_id, user_id, db)
    doc = (
        await db.execute(
            select(KBDocument).where(KBDocument.id == doc_id, KBDocument.kb_id == kb_id)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise AppError("document_not_found", status_code=404)
    return kb, doc


async def _store_scope(
    db: AsyncSession, user: User, kb: KnowledgeBase, doc: KBDocument, scope: Any
) -> ApiResponse:
    """Store *scope* on *doc*, record the change when there is one, and answer."""
    from types import SimpleNamespace

    from fim_one.core.audit.redact import diff_changes
    from fim_one.web.audit_events import record_resource as record_target

    before = doc.access_scope
    doc.access_scope = scope
    changes = diff_changes(_scope_summary(before), _scope_summary(scope))
    if changes:
        await record_target(
            db,
            user,
            actions.KB_DOCUMENT_ACCESS_UPDATE,
            "kb_document",
            SimpleNamespace(id=doc.id, name=doc.filename),
            org_id=kb.org_id,
            changes=changes,
            detail=f"knowledge_base={kb.id}",
        )
    await db.commit()
    await db.refresh(doc)
    return ApiResponse(data=_doc_to_response(doc).model_dump())


@router.put("/{kb_id}/documents/{doc_id}/access", response_model=ApiResponse)
async def update_document_access(
    kb_id: str,
    doc_id: str,
    body: KBDocumentAccessScope,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Limit who may retrieve the document. Owner only.

    Only the owner, the listed people and the members of the listed units
    retrieve it: a department with the departments below it, a group or a
    workspace with the people it lists. Both lists empty leaves the owner
    only; ``DELETE`` removes the limit. A unit must be an active one of an
    organization the owner is in, and a person must be a member of one;
    ids already in the limit are kept as they are (400
    ``invalid_access_scope`` names the others).
    """
    kb, doc = await _owned_document(kb_id, doc_id, current_user.id, db)
    bad_units, bad_users = await unknown_scope_entries(
        db,
        owner_id=kb.user_id,
        unit_ids=body.unit_ids,
        user_ids=body.user_ids,
        kept=doc.access_scope,
    )
    if bad_units or bad_users:
        raise AppError(
            "invalid_access_scope",
            status_code=400,
            detail="Some units or people cannot be chosen: "
            + ", ".join([*bad_units, *bad_users]),
            detail_args={"ids": ", ".join([*bad_units, *bad_users])},
        )
    return await _store_scope(
        db, current_user, kb, doc, normalize_scope(body.unit_ids, body.user_ids)
    )


@router.delete("/{kb_id}/documents/{doc_id}/access", response_model=ApiResponse)
async def remove_document_access(
    kb_id: str,
    doc_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Remove the document's limit: everyone who can use the knowledge base
    (through an agent or a workflow it is bound to) retrieves it again. Owner only."""
    kb, doc = await _owned_document(kb_id, doc_id, current_user.id, db)
    return await _store_scope(db, current_user, kb, doc, None)


@router.get("/{kb_id}/documents/{doc_id}/chunks", response_model=PaginatedResponse)
async def list_chunks(
    kb_id: str,
    doc_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    query: str = Query("", description="Filter chunks by text content"),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> PaginatedResponse:
    """List paginated chunks for a document."""
    _kb, doc = await _get_owned_doc(kb_id, doc_id, current_user.id, db)

    if doc.status != "ready":
        raise AppError(
            "document_not_ready",
            detail=f"Document is not ready (status: {doc.status})",
            detail_args={"status": doc.status},
        )

    manager = get_kb_manager()
    chunks, total = await manager.get_chunks_by_document(
        kb_id=kb_id, user_id=current_user.id, document_id=doc_id,
        page=page, size=size, query=query,
    )

    items = [
        ChunkResponse(
            id=c["id"],
            text=c["text"],
            chunk_index=c["chunk_index"],
            metadata=c.get("metadata"),
            content_hash=c["content_hash"],
        ).model_dump()
        for c in chunks
    ]

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        size=size,
        pages=math.ceil(total / size) if total else 0,
    )


@router.get("/{kb_id}/chunks/{chunk_id}", response_model=ApiResponse)
async def get_chunk(
    kb_id: str,
    chunk_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Get a single chunk by ID."""
    await _get_owned_kb(kb_id, current_user.id, db)

    manager = get_kb_manager()
    chunk = await manager.get_chunk(
        kb_id=kb_id, user_id=current_user.id, chunk_id=chunk_id,
    )
    if chunk is None:
        raise AppError("chunk_not_found", status_code=404)

    resp = ChunkResponse(
        id=chunk["id"],
        text=chunk["text"],
        chunk_index=chunk["chunk_index"],
        metadata=chunk.get("metadata"),
        content_hash=chunk["content_hash"],
    )
    return ApiResponse(data=resp.model_dump())


@router.put("/{kb_id}/chunks/{chunk_id}", response_model=ApiResponse)
async def update_chunk(
    kb_id: str,
    chunk_id: str,
    body: ChunkUpdate,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Update a chunk's text (re-embeds synchronously)."""
    await _get_owned_kb(kb_id, current_user.id, db)

    # Verify chunk exists and check document status
    manager = get_kb_manager()
    existing = await manager.get_chunk(
        kb_id=kb_id, user_id=current_user.id, chunk_id=chunk_id,
    )
    if existing is None:
        raise AppError("chunk_not_found", status_code=404)

    # Ensure the parent document is in "ready" status
    doc_id = existing.get("document_id", "")
    if doc_id:
        result = await db.execute(
            select(KBDocument).where(KBDocument.id == doc_id)
        )
        doc = result.scalar_one_or_none()
        if doc and doc.status != "ready":
            raise AppError(
                "document_not_ready",
                detail=f"Document is not ready (status: {doc.status})",
                detail_args={"status": doc.status},
            )

    updated = await manager.update_chunk_text(
        kb_id=kb_id, user_id=current_user.id,
        chunk_id=chunk_id, new_text=body.text,
    )
    if not updated:
        raise AppError("chunk_update_failed", status_code=500)

    # Return updated chunk
    chunk = await manager.get_chunk(
        kb_id=kb_id, user_id=current_user.id, chunk_id=chunk_id,
    )
    if chunk is None:
        raise AppError("chunk_not_found", status_code=404)
    resp = ChunkResponse(
        id=chunk["id"],
        text=chunk["text"],
        chunk_index=chunk["chunk_index"],
        metadata=chunk.get("metadata"),
        content_hash=chunk["content_hash"],
    )
    return ApiResponse(data=resp.model_dump())


@router.delete("/{kb_id}/chunks/{chunk_id}", response_model=ApiResponse)
async def delete_chunk(
    kb_id: str,
    chunk_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Delete a single chunk and decrement counters."""
    kb = await _get_owned_kb(kb_id, current_user.id, db)

    # Verify chunk exists and get its document_id
    manager = get_kb_manager()
    existing = await manager.get_chunk(
        kb_id=kb_id, user_id=current_user.id, chunk_id=chunk_id,
    )
    if existing is None:
        raise AppError("chunk_not_found", status_code=404)

    # Ensure the parent document is in "ready" status
    doc_id = existing.get("document_id", "")
    if doc_id:
        result = await db.execute(
            select(KBDocument).where(KBDocument.id == doc_id)
        )
        doc = result.scalar_one_or_none()
        if doc and doc.status != "ready":
            raise AppError(
                "document_not_ready",
                detail=f"Document is not ready (status: {doc.status})",
                detail_args={"status": doc.status},
            )

    deleted = await manager.delete_chunk(
        kb_id=kb_id, user_id=current_user.id, chunk_id=chunk_id,
    )
    if not deleted:
        raise AppError("chunk_delete_failed", status_code=500)

    # Decrement counters on KBDocument and KnowledgeBase
    if doc_id:
        result = await db.execute(
            select(KBDocument).where(KBDocument.id == doc_id)
        )
        doc = result.scalar_one_or_none()
        if doc:
            doc.chunk_count = max(0, doc.chunk_count - 1)

    kb.total_chunks = max(0, kb.total_chunks - 1)
    await db.commit()

    return ApiResponse(data={"deleted": chunk_id})


# ── Retrieval ────────────────────────────────────────────────────


@router.post("/{kb_id}/retrieve", response_model=ApiResponse)
async def retrieve_from_kb(
    kb_id: str,
    body: KBRetrieveRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    kb = await _get_owned_kb(kb_id, current_user.id, db)
    # The search embeds the query (a call to a model) and reads on sessions
    # of its own: this one holds no connection meanwhile.
    await release_session(db)

    manager = get_kb_manager()
    documents = await manager.retrieve(
        body.query,
        kb_id=kb_id,
        user_id=current_user.id,
        top_k=body.top_k,
        mode=kb.retrieval_mode,
        entry="kb_test",
        viewer_id=current_user.id,
    )

    results = [
        KBRetrieveResponse(
            content=doc.content,
            metadata=doc.metadata,
            score=doc.score or 0.0,
        ).model_dump()
        for doc in documents
    ]

    return ApiResponse(data=results)


@router.get("/{kb_id}/retrieval-stats", response_model=ApiResponse)
async def kb_retrieval_stats(
    kb_id: str,
    days: int = Query(default=30, ge=1, le=MAX_WINDOW_DAYS),
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """How often the knowledge base was searched and how often nothing matched.

    For whoever manages the knowledge base, which is its owner; anyone
    else gets the same 404 as for one that does not exist.
    """
    await _get_owned_kb(kb_id, current_user.id, db)
    stats = await retrieval_stats(db, kb_id, days)
    return ApiResponse(data=stats.as_dict())


# ── Overview ──────────────────────────────────────────────────────

# How many chunks are read from the start of a document for its excerpt.
_OVERVIEW_CHUNKS_PER_DOCUMENT = 5
# The knowledge bases an overview is being generated for in this process.
# A second request for one of them is refused instead of paying for the
# same model calls twice. Another process of the same deployment does not
# see this set: there the two generations both run and the one that
# finishes last is the one stored (the row is unique per knowledge base).
_generating_overviews: set[str] = set()


async def _ready_document_count(db: AsyncSession, kb_id: str) -> int:
    count = await db.execute(
        select(func.count())
        .select_from(KBDocument)
        .where(KBDocument.kb_id == kb_id, KBDocument.status == "ready")
    )
    return int(count.scalar_one())


def _overview_to_dict(row: KBOverview | None) -> dict[str, Any] | None:
    if row is None:
        return None
    generated_at = row.generated_at
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)
    return {
        "summary": row.summary,
        "documents": row.documents,
        "links": row.links,
        "documents_used": row.documents_used,
        "documents_total": row.documents_total,
        "model": row.model,
        "generated_at": generated_at.isoformat(),
    }


async def _overview_response(db: AsyncSession, kb_id: str) -> ApiResponse:
    row = (
        await db.execute(select(KBOverview).where(KBOverview.kb_id == kb_id))
    ).scalar_one_or_none()
    return ApiResponse(
        data={
            "overview": _overview_to_dict(row),
            "ready_documents": await _ready_document_count(db, kb_id),
            "generating": kb_id in _generating_overviews,
            "limits": kb_overview.limits(),
        }
    )


@router.get("/{kb_id}/overview", response_model=ApiResponse)
async def get_kb_overview(
    kb_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """The overview last generated for the knowledge base, if any. Owner only."""
    await _get_owned_kb(kb_id, current_user.id, db)
    return await _overview_response(db, kb_id)


@router.post("/{kb_id}/overview/generate", response_model=ApiResponse)
async def generate_kb_overview(
    kb_id: str,
    current_user: User = Depends(get_metered_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Generate the overview (summary, document index, links) and store it.

    Owner only. The quota is checked before anything is read
    (:func:`get_metered_user`) and again before each model call, and the
    model calls are recorded as the caller's under the ``kb_overview``
    entry. The stored overview is replaced only when the generation
    succeeds. While one generation for the knowledge base is under way
    in this process, another is refused (409 ``kb_overview_in_progress``)
    before it reads anything or calls a model.
    """
    kb = await _get_owned_kb(kb_id, current_user.id, db)
    if kb_id in _generating_overviews:
        raise AppError("kb_overview_in_progress", status_code=409)
    _generating_overviews.add(kb_id)
    try:
        await _generate_and_store_overview(kb, current_user, db)
    finally:
        # Also when the client went away and the request was cancelled.
        _generating_overviews.discard(kb_id)
    return await _overview_response(db, kb_id)


async def _generate_and_store_overview(
    kb: KnowledgeBase, current_user: User, db: AsyncSession
) -> None:
    from fim_one.core.utils import get_language_directive
    from fim_one.web.deps import get_effective_fast_llm

    kb_id = kb.id
    kb_name, kb_description, owner_id = kb.name, kb.description, kb.user_id
    caller_id = current_user.id
    documents = (
        await db.execute(
            select(KBDocument.id, KBDocument.filename)
            .where(KBDocument.kb_id == kb_id, KBDocument.status == "ready")
            .order_by(KBDocument.created_at.asc(), KBDocument.id.asc())
            .limit(kb_overview.MAX_DOCUMENTS)
        )
    ).all()
    if not documents:
        raise AppError("kb_overview_no_documents", status_code=400)
    ready_total = await _ready_document_count(db, kb_id)
    lang_directive = get_language_directive(current_user.preferred_language)
    llm = await get_effective_fast_llm(db)
    # Nothing is held on the database while the model works.
    await db.rollback()

    manager = get_kb_manager()
    excerpts: list[kb_overview.DocumentExcerpt] = []
    for doc_id, filename in documents:
        try:
            chunks, _ = await manager.get_chunks_by_document(
                kb_id=kb_id,
                user_id=owner_id,
                document_id=doc_id,
                page=1,
                size=_OVERVIEW_CHUNKS_PER_DOCUMENT,
            )
        except Exception:
            logger.warning("Chunks of document %s could not be read", doc_id, exc_info=True)
            chunks = []
        text = "\n".join(str(chunk.get("text") or "") for chunk in chunks)
        excerpts.append(
            kb_overview.DocumentExcerpt(
                id=doc_id, filename=filename, text=text[: kb_overview.CHARS_PER_DOCUMENT]
            )
        )

    # The quota was checked when the request came in. A generation is up
    # to eleven model calls, so it is checked again before each of them:
    # what the user had used then, plus what this request has consumed
    # since by its own meter (the chat turn's arithmetic).
    quota = await check_quota(provisional_principal(caller_id))
    meter = current_meter.get()

    async def _still_within_quota() -> None:
        consumed = meter.total() + meter.in_flight() if meter is not None else 0
        if quota.exhausted_after(consumed):
            raise AssemblyRefusal(TOKEN_QUOTA_EXCEEDED, 429)

    try:
        # One deadline for the whole generation: a model call that never
        # answers ends the request instead of holding it, and the knowledge
        # base's in-progress mark, for ever. The calls under way are
        # cancelled; the ones that finished are recorded.
        generated = await asyncio.wait_for(
            kb_overview.generate_overview(
                llm,
                kb_name=kb_name,
                kb_description=kb_description,
                excerpts=excerpts,
                lang_directive=lang_directive,
                before_call=_still_within_quota,
            ),
            timeout=kb_overview.GENERATION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Overview of knowledge base %s was not generated within %.0f seconds",
            kb_id,
            kb_overview.GENERATION_TIMEOUT_SECONDS,
        )
        raise AppError("kb_overview_timed_out", status_code=502) from None
    except AssemblyRefusal:
        # The quota ran out on the way: the calls made are recorded, the
        # overview made earlier stays.
        raise
    except Exception:
        logger.warning("Overview of knowledge base %s was not generated", kb_id, exc_info=True)
        raise AppError("kb_overview_failed", status_code=502) from None

    row = (
        await db.execute(select(KBOverview).where(KBOverview.kb_id == kb_id))
    ).scalar_one_or_none()
    if row is None:
        row = KBOverview(kb_id=kb_id)
        db.add(row)
    row.summary = generated.summary
    row.documents = generated.documents
    row.links = generated.links
    row.documents_used = len(generated.documents)
    row.documents_total = ready_total
    row.model = (llm.model_id or "")[:100] or None
    row.generated_at = datetime.now(UTC)
    try:
        await db.commit()
    except IntegrityError:
        # Another request stored one in the meantime, or the knowledge base
        # was deleted while the model worked.
        await db.rollback()
        raise AppError("kb_overview_failed", status_code=409) from None


# ── KB AI Chat ────────────────────────────────────────────────────


_KB_INTENT_PROMPT = """\
You are a Knowledge Base assistant. Detect the user's intent from their message.
Return JSON with:
- "intent": one of "retrieve", "annotate", "config", "general"
  - "retrieve": user wants to test search \
(keywords: search, find, retrieve, 搜索, 查找, 检索, 测试)
  - "annotate": user wants to annotate or summarize documents \
(keywords: annotate, summarize, label, 标注, 摘要, 总结, 描述文档)
  - "config": user asks about KB settings \
(keywords: chunk, size, overlap, setting, config, 分块, 配置, 参数, 设置)
  - "general": everything else
- "query": extracted search query string if intent is "retrieve", otherwise null"""

_KB_INTENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {
            "type": "string",
            "enum": ["retrieve", "annotate", "config", "general"],
        },
        "query": {"type": ["string", "null"]},
    },
    "required": ["intent"],
}

_KB_GENERAL_SYSTEM_PROMPT = """\
You are a helpful Knowledge Base assistant. Answer questions about the knowledge base \
configuration, document management, retrieval strategies, and best practices. \
Be concise and practical."""


def _build_kb_messages(
    system: str,
    user: str,
    lang_directive: str | None,
    history: list[dict[str, str]] | None = None,
) -> list[Any]:
    """Build messages list for KB AI chat calls."""
    from fim_one.core.model.types import ChatMessage

    if lang_directive:
        system = (
            system
            + f"\n\n{lang_directive} "
            "This applies to natural-language fields only. "
            "Keep JSON keys and technical fields in English."
        )
    msgs: list[ChatMessage] = [ChatMessage(role="system", content=system)]
    for turn in (history or []):
        msgs.append(ChatMessage(
            role=cast(Literal["system", "user", "assistant", "tool"], turn["role"]),
            content=turn["content"],
        ))
    msgs.append(ChatMessage(role="user", content=user))
    return msgs


class _KBAIChatRequest(BaseModel):
    message: str
    history: list[dict[str, Any]] = Field(default_factory=list)


@router.post("/{kb_id}/ai/chat")
async def kb_ai_chat(
    kb_id: str,
    req: _KBAIChatRequest,
    current_user: User = Depends(get_metered_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> dict[str, Any]:
    """Natural language interface for KB management (retrieve, annotate, config)."""
    try:
        from fim_one.core.model.structured import structured_llm_call
        from fim_one.core.utils import get_language_directive
        from fim_one.web.deps import get_effective_fast_llm

        kb = await _get_owned_kb(kb_id, current_user.id, db)
        lang_directive = get_language_directive(current_user.preferred_language)
        llm = await get_effective_fast_llm(db)

        # Step 1: detect intent
        intent_result: Any = await structured_llm_call(
            llm,
            _build_kb_messages(
                _KB_INTENT_PROMPT,
                req.message,
                lang_directive,
                history=req.history,
            ),
            schema=_KB_INTENT_SCHEMA,
            function_name="detect_kb_intent",
            default_value={"intent": "general", "query": None},
            temperature=0.0,
        )
        intent_data: dict[str, Any] = intent_result.value or {"intent": "general", "query": None}
        intent = intent_data.get("intent", "general")

        # Step 2: execute intent

        if intent == "retrieve":
            query = intent_data.get("query") or req.message
            manager = get_kb_manager()
            documents = await manager.retrieve(
                query,
                kb_id=kb_id,
                user_id=current_user.id,
                top_k=5,
                mode=kb.retrieval_mode,
                entry="kb_chat",
                viewer_id=current_user.id,
            )
            if not documents:
                return {
                    "ok": True,
                    "message": f'No results found for "{query}".',
                    "action": "retrieve",
                }
            lines = [f"Found {len(documents)} result(s) for \"{query}\":\n"]
            for i, doc in enumerate(documents, 1):
                score_str = f"{doc.score:.3f}" if doc.score is not None else "N/A"
                snippet = (doc.content or "").replace("\n", " ")[:200]
                if len(doc.content or "") > 200:
                    snippet += "..."
                lines.append(f"{i}. [score: {score_str}] {snippet}")
            return {"ok": True, "message": "\n".join(lines), "action": "retrieve"}

        if intent == "annotate":
            # Load all documents in this KB
            doc_result = await db.execute(
                select(KBDocument)
                .where(KBDocument.kb_id == kb_id)
                .order_by(KBDocument.created_at.asc())
            )
            docs = doc_result.scalars().all()
            if not docs:
                return {
                    "ok": True,
                    "message": "No documents found in this knowledge base.",
                    "action": "annotate",
                }

            doc_list = "\n".join(
                f"- {d.filename} ({d.file_type}, {d.chunk_count or 0} chunks, status: {d.status})"
                for d in docs
            )
            annotate_system = """\
You are a document annotation assistant. Given a list of documents in a knowledge base, \
generate a brief summary/description for each document based on its filename and file type. \
Be concise (1-2 sentences per document)."""
            annotate_user = (
                f"Knowledge base: {kb.name}\n"
                f"Description: {kb.description or 'N/A'}\n\n"
                f"Documents:\n{doc_list}\n\n"
                f"User request: {req.message}\n\n"
                "Generate a brief annotation/summary for each document."
            )
            annotate_messages = _build_kb_messages(
                annotate_system, annotate_user, lang_directive, history=req.history
            )
            # Use plain chat call (not structured) since we want free-form text
            response_text = await _plain_llm_call(llm, annotate_messages)
            n = len(docs)
            return {
                "ok": True,
                "message": f"Generated summaries for {n} document(s):\n\n{response_text}",
                "action": "annotate",
            }

        if intent == "config":
            config_info = (
                f"Knowledge Base: {kb.name}\n"
                f"Description: {kb.description or 'N/A'}\n"
                f"Chunk Strategy: {kb.chunk_strategy}\n"
                f"Chunk Size: {kb.chunk_size}\n"
                f"Chunk Overlap: {kb.chunk_overlap}\n"
                f"Retrieval Mode: {kb.retrieval_mode}\n"
                f"Document Count: {kb.document_count}\n"
                f"Total Chunks: {kb.total_chunks}\n"
            )
            config_system = """\
You are a knowledge base configuration advisor. Given the current KB configuration, \
analyze it and provide specific, actionable advice to improve retrieval quality. \
Consider the chunk size, overlap, strategy, and retrieval mode in relation to typical \
use cases. Be concise and practical."""
            config_user = (
                f"Current configuration:\n{config_info}\n\n"
                f"User question: {req.message}"
            )
            config_messages = _build_kb_messages(
                config_system, config_user, lang_directive, history=req.history
            )
            response_text = await _plain_llm_call(llm, config_messages)
            return {"ok": True, "message": response_text, "action": "config"}

        # intent == "general"
        kb_context = (
            f"Knowledge Base: {kb.name}\n"
            f"Description: {kb.description or 'N/A'}\n"
            f"Chunk Strategy: {kb.chunk_strategy}, "
            f"Size: {kb.chunk_size}, Overlap: {kb.chunk_overlap}\n"
            f"Retrieval Mode: {kb.retrieval_mode}\n"
            f"Documents: {kb.document_count}, Chunks: {kb.total_chunks}\n"
        )
        general_user = (
            f"Knowledge base context:\n{kb_context}\n\n"
            f"User question: {req.message}"
        )
        general_messages = _build_kb_messages(
            _KB_GENERAL_SYSTEM_PROMPT, general_user, lang_directive, history=req.history
        )
        response_text = await _plain_llm_call(llm, general_messages)
        return {"ok": True, "message": response_text, "action": "general"}

    except Exception as exc:
        logger.exception("kb_ai_chat error (kb=%s): %s", kb_id, exc)
        return {"ok": False, "message": str(exc), "action": "general"}


async def _plain_llm_call(llm: Any, messages: list[Any]) -> str:
    """Call the LLM for a plain text response (no structured output).

    Returns the assistant message content string.
    """
    result = await llm.chat(messages)
    # LLMResult.message is a ChatMessage with .content
    msg = result.message
    return msg.content or ""


@router.post("/{kb_id}/toggle", response_model=ApiResponse)
async def toggle_knowledge_base(
    kb_id: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_session),  # noqa: B008
) -> ApiResponse:
    """Toggle knowledge base status between active and suspended."""
    result = await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id))
    kb = result.scalar_one_or_none()
    if kb is None:
        raise AppError("kb_not_found", status_code=404)
    if kb.user_id != current_user.id:
        raise AppError("permission_denied", status_code=403)

    before = snapshot(kb, KB_AUDITED_FIELDS)
    kb.is_active = not kb.is_active
    await record_resource_change(db, current_user, actions.KB_UPDATE, "kb", kb, before)
    await db.commit()
    return ApiResponse(data={"id": kb_id, "is_active": kb.is_active})
