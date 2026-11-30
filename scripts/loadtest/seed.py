# ruff: noqa: E501, RUF001  (Chinese labels and endpoint tables)
"""Seed a throwaway FIM One database with a load-test data volume.

Rows are written through the application's own ORM tables
(``fim_one.db.models``), so column defaults and types are the application's.
Knowledge-base documents go through the running API instead (``kb``
sub-command), because chunking and vector indexing live behind it.

Never point this at a database whose data you want to keep: ``rows`` refuses
to run when the ``users`` table already holds a user it did not create.

Sub-commands (run from the repository root, ``PYTHONPATH=src``, with the same
``DATABASE_URL`` / ``JWT_SECRET_KEY`` the backend uses)::

    python scripts/loadtest/seed.py rows   [--scale 1.0]
    python scripts/loadtest/seed.py kb     --api http://127.0.0.1:18200 [--docs 400]
    python scripts/loadtest/seed.py targets --out scripts/loadtest/out/targets.json
    python scripts/loadtest/seed.py counts

``targets`` mints fresh access tokens (valid 120 minutes) for the bench users
and samples the resource ids the load test addresses; run it again before a
rerun.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from fim_one.db.models import (
    Agent,
    AuditLog,
    Connector,
    ConnectorCallLog,
    Conversation,
    KnowledgeBase,
    LoginHistory,
    Message,
    Organization,
    OrgMembership,
    SystemSetting,
    UsageLedger,
    User,
    Workflow,
    WorkflowRun,
)

BENCH_PREFIX = "lt_bench_"
OTHER_PREFIX = "lt_user_"
BENCH_USERS = 50
NOW = datetime.now(UTC)
DAYS = 90
rng = random.Random(20261112)

# Base volumes at --scale 1.0. Bench users own a fixed, larger share so the
# per-user pages they request have realistic depth.
BASE = {
    "users": 2000,
    "orgs": 20,
    "agents_per_bench": 20,
    "agents_other": 1000,
    "connectors": 100,
    "workflows_per_bench": 2,
    "workflows_other": 100,
    "runs_per_bench_workflow": 1500,
    "runs_per_other_workflow": 500,
    "convs_per_bench": 400,
    "convs_other": 40000,
    "msgs_per_conv": 8,
    "audit": 300000,
    "calls": 300000,
    "ledger": 500000,
    "logins": 100000,
    "kbs_per_bench": 5,
}

MODELS = ["gpt-5.6-sol", "gpt-5.6-luna", "claude-sonnet-4-6", "qwen3-max", "deepseek-v4"]
AUDIT_ACTIONS = [
    "agent.create", "agent.update", "agent.delete", "agent.publish",
    "connector.create", "connector.update", "kb.create", "kb.update",
    "workflow.create", "workflow.update", "workflow.run", "user.update",
    "user.set_quota", "user.force_logout", "settings.update", "org.member_add",
    "org.member_remove", "org.update", "api_key.create", "api_key.revoke",
    "export.users", "export.audit_log", "model.update", "auth.login",
]
CALL_URLS = [
    "/v1/orders", "/v1/customers", "/v1/contracts", "/api/invoice/query",
    "/api/hr/employees", "/rest/crm/opportunity", "/query", "/tools/call",
]
TITLE_POOL = [
    "季度经营分析", "合同条款比对", "客户投诉汇总", "供应商资质核查", "差旅报销规则",
    "项目周报生成", "招标文件要点", "销售数据透视", "会议纪要整理", "知识库问答",
    "数据库指标查询", "工单分类", "政策解读", "产品手册检索", "风险点梳理",
]
USER_TEXT = [
    "请根据附件里的数据，帮我整理本季度各区域的销售额和同比变化。",
    "这份合同的违约责任条款和我们标准模板有什么差异？请逐条列出。",
    "把上周的客户投诉按产品线分类，并给出处理建议。",
    "查询一下订单系统里本月未结算的订单数量和金额。",
    "根据制度文件说明一下差旅住宿的报销标准。",
    "帮我把这段会议录音的要点整理成纪要，列出待办和负责人。",
]
ASSISTANT_PARA = [
    "根据检索到的资料，本季度华东区域销售额为 1,284 万元，同比增长 12.6%；华南区域为 963 万元，同比下降 3.1%。",
    "与标准模板相比，该合同第 9.2 条将违约金上限由合同总额的 20% 调整为 30%，并删除了不可抗力的通知期限。",
    "投诉主要集中在交付延期（占 41%）和售后响应（占 27%），建议对交付环节设置里程碑提醒。",
    "订单系统返回 326 条未结算记录，合计金额 418.7 万元，其中超过 60 天的有 37 条。",
    "按照《差旅管理办法》第三章，一线城市住宿标准为每晚 600 元，其他城市为每晚 450 元。",
    "会议形成三项决议：一是下周三前完成需求评审；二是测试环境本月底交付；三是每周五同步进度。",
    "以下为分步骤的处理建议，供参考。首先核对原始数据来源，其次确认统计口径，最后与上期报表对比。",
    "如需进一步细化，可以提供更具体的时间范围或部门名称，我会重新检索并汇总。",
]
SEARCH_WORD = "季度报告"  # planted in ~2% of conversations for the search tests


def ts_in_window() -> datetime:
    return NOW - timedelta(seconds=rng.uniform(0, DAYS * 86400))


def uid() -> str:
    return str(uuid.uuid4())


def get_engine() -> AsyncEngine:
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql"):
        sys.exit("DATABASE_URL must point at the load-test PostgreSQL")
    return create_async_engine(url)


async def bulk(engine: AsyncEngine, model: Any, rows: list[dict[str, Any]], batch: int = 5000) -> None:
    table = model.__table__
    async with engine.begin() as conn:
        for i in range(0, len(rows), batch):
            await conn.execute(insert(table), rows[i : i + batch])


# --------------------------------------------------------------------------- rows


async def seed_rows(scale: float) -> None:
    from fim_one.web.auth import hash_password

    v = {k: (max(1, int(n * scale)) if k not in ("msgs_per_conv",) else n) for k, n in BASE.items()}
    if v["users"] <= BENCH_USERS:
        sys.exit(
            f"--scale {scale} leaves {v['users']} users, and {BENCH_USERS} of them are bench users: "
            f"use a scale above {BENCH_USERS / BASE['users']}"
        )
    engine = get_engine()
    async with engine.connect() as conn:
        foreign = (
            await conn.execute(
                select(func.count()).select_from(User.__table__).where(
                    ~User.username.startswith("lt_")
                )
            )
        ).scalar_one()
        existing = (await conn.execute(select(func.count()).select_from(User.__table__))).scalar_one()
    if foreign:
        sys.exit(f"refusing: {foreign} user(s) here were not created by this script")
    if existing:
        sys.exit("refusing: the database already holds seeded rows; recreate it first")

    t0 = time.time()
    pw = hash_password("LoadTest-2026!")

    # users ------------------------------------------------------------
    users: list[dict[str, Any]] = []
    for i in range(v["users"]):
        bench = i < BENCH_USERS
        name = f"{BENCH_PREFIX}{i:02d}" if bench else f"{OTHER_PREFIX}{i:05d}"
        users.append(
            {
                "id": uid(),
                "username": name,
                "display_name": name,
                "email": f"{name}@loadtest.local",
                "email_verified": True,
                "password_hash": pw,
                "is_admin": bench,
                "is_active": True,
                "onboarding_completed": True,
                "created_at": NOW - timedelta(days=DAYS + rng.uniform(0, 200)),
            }
        )
    await bulk(engine, User, users)
    bench_ids = [u["id"] for u in users[:BENCH_USERS]]
    other_ids = [u["id"] for u in users[BENCH_USERS:]]
    all_ids = bench_ids + other_ids
    uname = {u["id"]: u["username"] for u in users}

    # organizations + memberships ---------------------------------------
    orgs = [
        {
            "id": uid(),
            "name": f"压测组织 {k:02d}",
            "slug": f"lt-org-{k:02d}",
            "owner_id": bench_ids[k % BENCH_USERS],
            "created_at": NOW - timedelta(days=DAYS + 30),
        }
        for k in range(v["orgs"])
    ]
    await bulk(engine, Organization, orgs)
    org_ids = [o["id"] for o in orgs]
    org_of: dict[str, str] = {}
    members = []
    for n, user_id in enumerate(all_ids):
        org_id = org_ids[n % len(org_ids)]
        org_of[user_id] = org_id
        is_owner = any(o["owner_id"] == user_id and o["id"] == org_id for o in orgs)
        role = "owner" if is_owner else ("admin" if user_id in bench_ids else "member")
        members.append({"id": uid(), "org_id": org_id, "user_id": user_id, "role": role})
    await bulk(engine, OrgMembership, members)

    # agents --------------------------------------------------------------
    agents = []

    def agent_row(owner: str, k: int) -> dict[str, Any]:
        shared = rng.random() < 0.3
        return {
            "id": uid(),
            "user_id": owner,
            "name": f"{rng.choice(TITLE_POOL)}助手 {k}",
            "description": "用于压测的智能体，配置了知识库与连接器。",
            "instructions": "你是企业内部助手。回答时引用来源，不确定时说明。" * 3,
            "execution_mode": rng.choice(["react", "dag", "auto"]),
            "status": rng.choice(["draft", "published", "published"]),
            "visibility": "org" if shared else "personal",
            "org_id": org_of[owner] if shared else None,
            "model_config_json": {"model": rng.choice(MODELS)},
            "tool_categories": ["web", "knowledge"],
            "suggested_prompts": ["总结本周数据", "检索相关制度"],
            "created_at": ts_in_window(),
        }

    for owner in bench_ids:
        agents += [agent_row(owner, k) for k in range(v["agents_per_bench"])]
    agents += [agent_row(rng.choice(other_ids), k) for k in range(v["agents_other"])]
    await bulk(engine, Agent, agents)
    agent_ids = [a["id"] for a in agents]
    agents_of: dict[str, list[str]] = {}
    for a in agents:
        agents_of.setdefault(a["user_id"], []).append(a["id"])

    # connectors ----------------------------------------------------------
    connectors = [
        {
            "id": uid(),
            "user_id": rng.choice(bench_ids),
            "name": f"业务系统连接器 {k:03d}",
            "type": rng.choice(["api", "api", "database"]),
            "base_url": f"https://erp{k}.example.internal",
            "created_at": ts_in_window(),
        }
        for k in range(v["connectors"])
    ]
    await bulk(engine, Connector, connectors)

    # knowledge bases (rows only; documents for one bench user via `kb`) ---
    kbs = [
        {
            "id": uid(),
            "user_id": owner,
            "name": f"知识库 {k}",
            "description": "制度、合同与产品手册",
            "created_at": ts_in_window(),
        }
        for owner in bench_ids
        for k in range(v["kbs_per_bench"])
    ]
    await bulk(engine, KnowledgeBase, kbs)

    # workflows + runs ------------------------------------------------------
    blueprint = {
        "nodes": [
            {"id": "start_1", "type": "start", "position": {"x": 0, "y": 0}, "data": {"type": "START"}},
            {"id": "end_1", "type": "end", "position": {"x": 400, "y": 0}, "data": {"type": "END"}},
        ],
        "edges": [{"id": "e-start_1-end_1", "source": "start_1", "target": "end_1"}],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }
    workflows = []
    for owner in bench_ids:
        workflows += [
            {"id": uid(), "user_id": owner, "name": f"审批流程 {k}", "blueprint": blueprint,
             "status": "active", "created_at": NOW - timedelta(days=DAYS)}
            for k in range(v["workflows_per_bench"])
        ]
    workflows += [
        {"id": uid(), "user_id": rng.choice(other_ids), "name": f"数据流程 {k}", "blueprint": blueprint,
         "status": "active", "created_at": NOW - timedelta(days=DAYS)}
        for k in range(v["workflows_other"])
    ]
    await bulk(engine, Workflow, workflows)
    runs = []
    for w in workflows:
        n = v["runs_per_bench_workflow"] if w["user_id"] in bench_ids else v["runs_per_other_workflow"]
        for _ in range(n):
            started = ts_in_window()
            dur = int(rng.lognormvariate(7.5, 0.8))
            status = rng.choices(["completed", "failed", "cancelled"], [90, 8, 2])[0]
            runs.append(
                {
                    "id": uid(),
                    "workflow_id": w["id"],
                    "user_id": w["user_id"],
                    "blueprint_snapshot": blueprint,
                    "inputs": {"query": rng.choice(USER_TEXT)},
                    "outputs": {"result": rng.choice(ASSISTANT_PARA)} if status == "completed" else None,
                    "node_results": {
                        "start_1": {"status": "completed", "duration": 3},
                        "end_1": {"status": status, "duration": dur},
                    },
                    "status": status,
                    "mode": rng.choice(["interactive", "trigger", "schedule", "batch"]),
                    "started_at": started,
                    "completed_at": started + timedelta(milliseconds=dur),
                    "duration_ms": dur,
                    "error": "节点超时" if status == "failed" else None,
                    "total_tokens": rng.randint(0, 6000),
                    "created_at": started,
                }
            )
    await bulk(engine, WorkflowRun, runs, batch=2000)
    run_ids = [r["id"] for r in runs]
    del runs

    # conversations + messages ------------------------------------------------
    conv_owner = [u for u in bench_ids for _ in range(v["convs_per_bench"])]
    conv_owner += [rng.choice(other_ids) for _ in range(v["convs_other"])]
    convs, msgs = [], []
    for owner in conv_owner:
        created = ts_in_window()
        planted = rng.random() < 0.02
        title = rng.choice(TITLE_POOL) + (f" {SEARCH_WORD}" if planted else "") + f" {rng.randint(1, 999)}"
        cid = uid()
        mine = agents_of.get(owner)
        convs.append(
            {
                "id": cid,
                "user_id": owner,
                "title": title,
                "mode": rng.choice(["react", "dag"]),
                "agent_id": rng.choice(mine) if mine and rng.random() < 0.6 else None,
                "status": "active" if rng.random() < 0.9 else "archived",
                "starred": rng.random() < 0.05,
                "model_name": rng.choice(MODELS),
                "total_tokens": rng.randint(500, 40000),
                "created_at": created,
            }
        )
        for m in range(v["msgs_per_conv"]):
            user_turn = m % 2 == 0
            content = (
                rng.choice(USER_TEXT)
                if user_turn
                else "\n\n".join(rng.sample(ASSISTANT_PARA, k=rng.randint(2, 5)))
            )
            if planted and m == 0:
                content += f"（{SEARCH_WORD}）"
            msgs.append(
                {
                    "id": uid(),
                    "conversation_id": cid,
                    "role": "user" if user_turn else "assistant",
                    "content": content,
                    "message_type": "text",
                    "metadata": None if user_turn else {"model": rng.choice(MODELS), "tokens": rng.randint(200, 4000)},
                    "created_at": created + timedelta(seconds=m * 20),
                }
            )
        if len(msgs) >= 40000:
            await bulk(engine, Conversation, convs)
            await bulk(engine, Message, msgs)
            convs, msgs = [], []
    await bulk(engine, Conversation, convs)
    await bulk(engine, Message, msgs)

    # audit log -------------------------------------------------------------
    def audit_row() -> dict[str, Any]:
        actor = rng.choice(all_ids)
        action = rng.choice(AUDIT_ACTIONS)
        return {
            "id": uid(),
            "admin_id": actor,
            "admin_username": uname[actor],
            "actor_kind": "admin" if actor in bench_ids else "user",
            "auth_method": rng.choice(["session", "session", "api_key"]),
            "action": action,
            "org_id": org_of[actor] if rng.random() < 0.7 else None,
            "target_type": action.split(".")[0],
            "target_id": rng.choice(agent_ids),
            "target_label": rng.choice(TITLE_POOL),
            "outcome": rng.choices(["success", "denied", "failed"], [94, 3, 3])[0],
            "changes": {"name": {"from": "旧名称", "to": "新名称"}} if action.endswith("update") else None,
            "detail": None,
            "ip_address": f"10.{rng.randint(0, 20)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/141.0",
            "request_id": uid(),
            "created_at": ts_in_window(),
        }

    for start in range(0, v["audit"], 50000):
        await bulk(engine, AuditLog, [audit_row() for _ in range(min(50000, v["audit"] - start))])

    # connector call log ------------------------------------------------------
    def call_row() -> dict[str, Any]:
        c = rng.choice(connectors)
        user = rng.choice(all_ids)
        ok = rng.random() < 0.95
        kind = "database" if c["type"] == "database" else rng.choice(["connector", "connector", "mcp"])
        return {
            "id": uid(),
            "connector_id": c["id"],
            "connector_name": c["name"],
            "action_id": None,
            "action_name": rng.choice(["查询订单", "查询客户", "合同检索", "员工信息", "run_sql"]),
            "conversation_id": None,
            "user_id": user,
            "agent_id": rng.choice(agent_ids),
            "request_method": rng.choice(["GET", "GET", "POST"]),
            "request_url": c["base_url"] + rng.choice(CALL_URLS),
            "response_status": 200 if ok else rng.choice([400, 401, 500, 504]),
            "response_time_ms": int(rng.lognormvariate(5.5, 0.7)),
            "success": ok,
            "error_message": None if ok else "upstream error",
            "resource_kind": kind,
            "workflow_run_id": rng.choice(run_ids) if rng.random() < 0.2 else None,
            "entry": rng.choice(["chat", "workflow", "api"]),
            "credential_source": rng.choice(["owner", "user"]),
            "org_id": org_of[user] if rng.random() < 0.7 else None,
            "created_at": ts_in_window(),
        }

    for start in range(0, v["calls"], 50000):
        await bulk(engine, ConnectorCallLog, [call_row() for _ in range(min(50000, v["calls"] - start))])

    # usage ledger --------------------------------------------------------------
    wf_ids = [w["id"] for w in workflows]

    def ledger_row() -> dict[str, Any]:
        user = rng.choice(all_ids)
        wf = rng.random() < 0.25
        p, c = rng.randint(200, 12000), rng.randint(50, 3000)
        return {
            "id": uid(),
            "created_at": ts_in_window(),
            "user_id": user,
            "org_id": org_of[user] if rng.random() < 0.6 else None,
            "source_type": "workflow_run" if wf else "conversation",
            "source_id": uid(),
            "entry": rng.choice(["interactive", "trigger"]) if wf else rng.choice(["chat", "dag", "auto"]),
            "agent_id": None if wf else rng.choice(agent_ids),
            "workflow_id": rng.choice(wf_ids) if wf else None,
            "model": rng.choice(MODELS),
            "prompt_tokens": p,
            "completion_tokens": c,
            "total_tokens": p + c,
        }

    for start in range(0, v["ledger"], 50000):
        await bulk(engine, UsageLedger, [ledger_row() for _ in range(min(50000, v["ledger"] - start))])

    # login history ----------------------------------------------------------------
    def login_row() -> dict[str, Any]:
        user = rng.choice(all_ids)
        ok = rng.random() < 0.93
        return {
            "id": uid(),
            "user_id": user,
            "username": uname[user],
            "email": f"{uname[user]}@loadtest.local",
            "ip_address": f"10.{rng.randint(0, 20)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
            "user_agent": "Mozilla/5.0 Chrome/141.0",
            "success": ok,
            "failure_reason": None if ok else "invalid_password",
            "method": rng.choice(["password", "password", "email_code"]),
            "created_at": ts_in_window(),
        }

    for start in range(0, v["logins"], 50000):
        await bulk(engine, LoginHistory, [login_row() for _ in range(min(50000, v["logins"] - start))])

    # modules the pages under test belong to -----------------------------------------
    async with engine.begin() as conn:
        await conn.execute(
            insert(SystemSetting.__table__),
            [{"key": "feature.workflows", "value": "true"}, {"key": "feature.skills", "value": "true"}],
        )
        await conn.execute(text("ANALYZE"))
    await engine.dispose()
    print(f"seeded in {time.time() - t0:.0f}s")


# --------------------------------------------------------------------------- kb

DOC_TOPICS = ["差旅管理办法", "采购管理制度", "合同审批流程", "信息安全规范", "产品使用手册", "客户服务规范"]


def make_doc(k: int) -> str:
    topic = DOC_TOPICS[k % len(DOC_TOPICS)]
    parts = [f"# {topic}（第 {k} 版）\n"]
    for sec in range(1, 13):
        parts.append(f"\n## 第 {sec} 章\n")
        for _ in range(4):
            parts.append(rng.choice(ASSISTANT_PARA) + rng.choice(USER_TEXT) + "\n")
    return "".join(parts)


async def seed_kb(api: str, docs: int, kb_id: str | None = None, first: int = 0) -> None:
    import httpx

    from fim_one.web.auth import create_access_token

    engine = get_engine()
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                select(User.id, User.email).where(User.username == f"{BENCH_PREFIX}00")
            )
        ).one()
    await engine.dispose()
    headers = {"Authorization": f"Bearer {create_access_token(row.id, row.email)}"}
    async with httpx.AsyncClient(base_url=api, headers=headers, timeout=60, trust_env=False) as client:
        if kb_id is None:
            r = await client.post("/api/knowledge-bases", json={"name": "压测检索库", "description": "制度与手册"})
            r.raise_for_status()
            kb_id = r.json()["data"]["id"]
        sem = asyncio.Semaphore(8)

        async def one(k: int) -> None:
            async with sem:
                resp = await client.post(
                    f"/api/knowledge-bases/{kb_id}/documents/create",
                    json={"filename": f"doc_{k:04d}.md", "content": make_doc(k)},
                )
                resp.raise_for_status()

        await asyncio.gather(*(one(k) for k in range(first, first + docs)))
        # ingestion runs in the background; wait until every document left "processing"
        for _ in range(600):
            r = await client.get(f"/api/knowledge-bases/{kb_id}")
            data = r.json()["data"]
            if data.get("document_count", 0) >= first + docs:
                break
            await asyncio.sleep(2)
        print(f"kb {kb_id}: {data.get('document_count')} documents, {data.get('total_chunks')} chunks")


# --------------------------------------------------------------------------- targets


async def write_targets(out: Path, per_user: int = 30) -> None:
    from fim_one.web.auth import create_access_token

    engine = get_engine()
    async with engine.connect() as conn:
        bench = (
            await conn.execute(
                select(User.id, User.email, User.username)
                .where(User.username.startswith(BENCH_PREFIX))
                .order_by(User.username)
            )
        ).all()
        users = []
        for b in bench:
            convs = (
                await conn.execute(
                    select(Conversation.id).where(Conversation.user_id == b.id).order_by(func.random()).limit(per_user)
                )
            ).scalars().all()
            agents = (
                await conn.execute(select(Agent.id).where(Agent.user_id == b.id).limit(per_user))
            ).scalars().all()
            wfs = (await conn.execute(select(Workflow.id).where(Workflow.user_id == b.id))).scalars().all()
            org = (
                await conn.execute(
                    select(OrgMembership.org_id).where(
                        OrgMembership.user_id == b.id, OrgMembership.role.in_(["owner", "admin"])
                    )
                )
            ).scalars().first()
            kb = (
                await conn.execute(
                    select(KnowledgeBase.id)
                    .where(KnowledgeBase.user_id == b.id)
                    .order_by(KnowledgeBase.total_chunks.desc())
                )
            ).scalars().first()
            users.append(
                {
                    "username": b.username,
                    "token": create_access_token(b.id, b.email),
                    "user_id": b.id,
                    "conv_ids": list(convs),
                    "agent_ids": list(agents),
                    "workflow_ids": list(wfs),
                    "org_id": org,
                    "kb_id": kb,
                }
            )
        some_user = (
            await conn.execute(select(User.id).where(User.username.startswith(OTHER_PREFIX)).limit(1))
        ).scalar_one()
    await engine.dispose()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "search_word": SEARCH_WORD,
                "other_user_id": some_user,
                "date_from": (NOW - timedelta(days=7)).date().isoformat(),
                "date_to": NOW.date().isoformat(),
                "users": users,
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(f"wrote {out} ({len(users)} users)")


async def counts() -> None:
    engine = get_engine()
    tables = [
        "users", "organizations", "org_memberships", "agents", "connectors", "knowledge_bases",
        "kb_documents", "workflows", "workflow_runs", "conversations", "messages", "audit_logs",
        "connector_call_logs", "usage_ledger", "login_history",
    ]
    async with engine.connect() as conn:
        res = {}
        for t in tables:
            try:
                res[t] = (await conn.execute(text(f"SELECT count(*) FROM {t}"))).scalar_one()
            except Exception as exc:
                res[t] = f"n/a ({type(exc).__name__})"
                await conn.rollback()
        size = (await conn.execute(text("SELECT pg_size_pretty(pg_database_size(current_database()))"))).scalar_one()
    await engine.dispose()
    print(json.dumps({"rows": res, "database_size": size}, ensure_ascii=False, indent=1))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rows")
    r.add_argument("--scale", type=float, default=1.0)
    k = sub.add_parser("kb")
    k.add_argument("--api", default="http://127.0.0.1:18200")
    k.add_argument("--docs", type=int, default=400)
    k.add_argument("--kb-id", default=None, help="add to this knowledge base instead of creating one")
    k.add_argument("--first", type=int, default=0, help="number of the first document (doc_NNNN.md)")
    t = sub.add_parser("targets")
    t.add_argument("--out", type=Path, default=Path("scripts/loadtest/out/targets.json"))
    sub.add_parser("counts")
    a = p.parse_args()
    if a.cmd == "rows":
        asyncio.run(seed_rows(a.scale))
    elif a.cmd == "kb":
        asyncio.run(seed_kb(a.api, a.docs, a.kb_id, a.first))
    elif a.cmd == "targets":
        asyncio.run(write_targets(a.out))
    else:
        asyncio.run(counts())


if __name__ == "__main__":
    main()
