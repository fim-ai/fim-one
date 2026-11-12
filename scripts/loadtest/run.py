# ruff: noqa: E501, RUF001  (Chinese labels and endpoint tables)
"""Closed-loop load test of FIM One's non-inference HTTP endpoints.

Model: for each endpoint and each concurrency level N, N virtual users send
requests back to back (no think time) for ``--warmup`` seconds, which are
discarded, then for ``--duration`` seconds, which are measured. Each virtual
user is one of the bench users in ``targets.json`` (round-robin) and uses
that user's access token and resource ids. One endpoint is under load at a
time (``--mode isolated``); ``--mode mixed`` runs every selected endpoint
at once, each virtual user picking one at random per request.

A request is counted when it completes after the warm-up, whenever it
started; no new request starts after the measured window, so a level lasts
at most warm-up + duration + client time-out. A response counts as an error when the status is not 2xx or the request
raised (time-out, connection error). Latency is measured on the client from
sending the request to receiving the whole body.

Only dependencies: Python 3.11 and aiohttp (already a FIM One dependency).
httpx is not used as the client: in a check against a one-line FastAPI app
its connection pool fell from about 1,500 to 530 requests/s between 10 and
100 concurrent connections, so it would have measured itself.

    python scripts/loadtest/run.py --targets scripts/loadtest/out/targets.json \
        --base http://127.0.0.1:18200 --levels 1,10,50,100 --warmup 3 --duration 15 \
        --out scripts/loadtest/out/results

Writes ``<out>.json`` (raw per-level numbers) and ``<out>.md`` (tables).
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import platform
import random
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp

# Targets per class, seconds (the requirement under test).
CLASS_TARGET = {"界面操作": 3.0, "查询": 5.0, "报表": 8.0}

U = dict[str, Any]  # one bench user's entry in targets.json
G = dict[str, Any]  # the targets.json document


@dataclass
class Endpoint:
    key: str
    cls: str
    method: str
    path: Callable[[U, G, random.Random], str]
    body: Callable[[U, G, random.Random], Any] | None = None
    note: str = ""
    as_user: int | None = None  # pin every virtual user to bench user N (resource owned by one user)


def pick(seq: list[str], r: random.Random) -> str:
    return r.choice(seq)


ENDPOINTS: list[Endpoint] = [
    # ---- baseline: no database, no auth (separates client/framework cost) --
    Endpoint("health.version", "界面操作", "GET", lambda u, g, r: "/api/version",
             note="基线：版本信息，只读一次系统设置，不鉴权"),
    # ---- 界面操作: the calls behind common pages ----------------------------
    Endpoint("auth.me", "界面操作", "GET", lambda u, g, r: "/api/auth/me", note="每个页面加载时取当前用户"),
    Endpoint("conversations.list", "界面操作", "GET",
             lambda u, g, r: "/api/conversations?page=1&size=20", note="对话侧栏列表"),
    Endpoint("conversations.detail", "界面操作", "GET",
             lambda u, g, r: f"/api/conversations/{pick(u['conv_ids'], r)}", note="打开一个对话（含全部消息）"),
    Endpoint("conversations.rename", "界面操作", "PATCH",
             lambda u, g, r: f"/api/conversations/{pick(u['conv_ids'], r)}",
             body=lambda u, g, r: {"title": f"压测改名 {r.randint(1, 10**6)}"}, note="保存：对话改名"),
    Endpoint("agents.list", "界面操作", "GET", lambda u, g, r: "/api/agents?page=1&size=20", note="智能体列表页"),
    Endpoint("agents.detail", "界面操作", "GET",
             lambda u, g, r: f"/api/agents/{pick(u['agent_ids'], r)}", note="智能体编辑页加载"),
    Endpoint("agents.save", "界面操作", "PUT",
             lambda u, g, r: f"/api/agents/{pick(u['agent_ids'], r)}",
             body=lambda u, g, r: {"description": f"压测保存 {r.randint(1, 10**6)}"}, note="保存：智能体编辑"),
    Endpoint("workflows.list", "界面操作", "GET", lambda u, g, r: "/api/workflows?page=1&size=20", note="工作流列表页"),
    Endpoint("workflows.detail", "界面操作", "GET",
             lambda u, g, r: f"/api/workflows/{pick(u['workflow_ids'], r)}", note="工作流编辑器加载"),
    Endpoint("workflows.runs", "界面操作", "GET",
             lambda u, g, r: f"/api/workflows/{pick(u['workflow_ids'], r)}/runs?page=1&size=20",
             note="工作流运行记录页（该流程 1,500 条运行）"),
    Endpoint("kb.list", "界面操作", "GET", lambda u, g, r: "/api/knowledge-bases?page=1&size=20", note="知识库列表页"),
    Endpoint("orgs.list", "界面操作", "GET", lambda u, g, r: "/api/orgs", note="组织列表"),
    Endpoint("admin.users", "界面操作", "GET", lambda u, g, r: "/api/admin/users?page=1&size=20", note="后台用户列表"),
    # ---- 查询: search, filtered lists, audit queries, retrieval -------------
    Endpoint("conversations.search", "查询", "GET",
             lambda u, g, r: f"/api/conversations?page=1&size=20&q={g['search_word']}",
             note="按关键词搜本人对话（标题与消息正文 ILIKE）"),
    Endpoint("admin.conversations.search", "查询", "GET",
             lambda u, g, r: f"/api/admin/conversations?page=1&size=20&q={g['search_word']}",
             note="后台全平台对话搜索"),
    Endpoint("admin.users.search", "查询", "GET",
             lambda u, g, r: "/api/admin/users?page=1&size=20&q=lt_user_01", note="后台按用户名搜用户"),
    Endpoint("admin.audit.page1", "查询", "GET",
             lambda u, g, r: "/api/admin/audit-log?page=1&size=50", note="审计日志首页（无筛选）"),
    Endpoint("admin.audit.filtered", "查询", "GET",
             lambda u, g, r: (f"/api/admin/audit-log?page=1&size=50&action=agent.update"
                              f"&date_from={g['date_from']}&date_to={g['date_to']}"),
             note="审计日志：按动作 + 近 7 天筛选"),
    Endpoint("admin.audit.deep", "查询", "GET",
             lambda u, g, r: "/api/admin/audit-log?page=200&size=50", note="审计日志第 200 页（深分页）"),
    Endpoint("admin.audit.by_user", "查询", "GET",
             lambda u, g, r: f"/api/admin/audit-log?page=1&size=50&admin_id={g['other_user_id']}",
             note="审计日志：按操作人筛选"),
    Endpoint("org.audit", "查询", "GET",
             lambda u, g, r: f"/api/orgs/{u['org_id']}/audit-log?page=1&size=50", note="组织管理员看本组织审计日志"),
    Endpoint("admin.calllog.failed", "查询", "GET",
             lambda u, g, r: "/api/admin/call-log?page=1&size=50&outcome=failed", note="调用日志：失败调用"),
    Endpoint("admin.calllog.kind", "查询", "GET",
             lambda u, g, r: (f"/api/admin/call-log?page=1&size=50&kind=database"
                              f"&date_from={g['date_from']}&date_to={g['date_to']}"),
             note="调用日志：数据库类 + 近 7 天"),
    Endpoint("admin.login_history", "查询", "GET",
             lambda u, g, r: "/api/admin/login-history?page=1&size=50", note="登录记录"),
    Endpoint("kb.retrieve", "查询", "POST",
             lambda u, g, r: f"/api/knowledge-bases/{u['kb_id']}/retrieve",
             body=lambda u, g, r: {"query": r.choice(["差旅住宿报销标准", "合同违约金上限", "未结算订单", "会议决议"]),
                                   "top_k": 5},
             note="知识库检索（hybrid，本地桩向量，不含嵌入模型耗时）", as_user=0),
    # ---- 报表: statistics, analytics, usage, exports ------------------------
    Endpoint("dashboard.stats", "报表", "GET", lambda u, g, r: "/api/dashboard/stats", note="首页仪表盘统计"),
    Endpoint("me.usage", "报表", "GET", lambda u, g, r: "/api/me/usage?period=month", note="个人用量（本月）"),
    Endpoint("admin.stats", "报表", "GET", lambda u, g, r: "/api/admin/stats", note="后台概览统计"),
    Endpoint("admin.analytics.usage", "报表", "GET",
             lambda u, g, r: "/api/admin/analytics/usage?period=month&top_n=20", note="用户用量排行（本月）"),
    Endpoint("admin.analytics.trends", "报表", "GET", lambda u, g, r: "/api/admin/analytics/trends", note="近 30 天每日用量趋势"),
    Endpoint("admin.analytics.by_agent", "报表", "GET",
             lambda u, g, r: "/api/admin/analytics/by-agent?period=30d", note="按智能体统计"),
    Endpoint("admin.analytics.by_connector", "报表", "GET",
             lambda u, g, r: "/api/admin/analytics/by-connector?period=30d", note="按连接器统计"),
    Endpoint("admin.analytics.by_workflow", "报表", "GET",
             lambda u, g, r: "/api/admin/analytics/by-workflow?period=30d", note="按工作流统计"),
    Endpoint("admin.analytics.cost", "报表", "GET",
             lambda u, g, r: "/api/admin/analytics/cost-projection", note="成本预测"),
    Endpoint("admin.connector_stats", "报表", "GET", lambda u, g, r: "/api/admin/connector-stats", note="连接器调用统计"),
    Endpoint("admin.login_stats", "报表", "GET", lambda u, g, r: "/api/admin/login-history/stats", note="登录统计"),
    Endpoint("workflow.stats", "报表", "GET",
             lambda u, g, r: f"/api/workflows/{pick(u['workflow_ids'], r)}/stats", note="单个工作流运行统计"),
    Endpoint("workflow.analytics", "报表", "GET",
             lambda u, g, r: f"/api/workflows/{pick(u['workflow_ids'], r)}/analytics", note="单个工作流分析"),
    Endpoint("workflow.runs_export", "报表", "GET",
             lambda u, g, r: f"/api/workflows/{pick(u['workflow_ids'], r)}/runs/export",
             note="导出单个工作流运行记录"),
    Endpoint("admin.audit.export", "报表", "GET",
             lambda u, g, r: f"/api/admin/audit-log/export?date_from={g['date_from']}&date_to={g['date_to']}",
             note="导出近 7 天审计日志 CSV（上限 10,000 行）"),
    Endpoint("admin.export.users", "报表", "GET", lambda u, g, r: "/api/admin/export/users", note="导出全部用户 CSV"),
    Endpoint("admin.export.conversations", "报表", "GET",
             lambda u, g, r: "/api/admin/export/conversations", note="导出全部对话 CSV"),
]


@dataclass
class Sample:
    lat: list[float] = field(default_factory=list)
    errors: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    bytes: int = 0


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(p / 100 * len(s) + 0.5) - 1))
    return s[k]


async def run_level(
    client: aiohttp.ClientSession, eps: list[Endpoint], g: G, n: int, warmup: float, duration: float, seed: int
) -> dict[str, Sample]:
    samples = {e.key: Sample() for e in eps}
    t_start = time.perf_counter()
    t_measure = t_start + warmup
    t_end = t_measure + duration
    users = g["users"]
    base = g["_base"]

    async def vu(i: int) -> None:
        r = random.Random(seed * 1000 + i)
        while True:
            now = time.perf_counter()
            if now >= t_end:
                return
            e = eps[0] if len(eps) == 1 else r.choice(eps)
            u = users[e.as_user] if e.as_user is not None else users[i % len(users)]
            headers = {"Authorization": f"Bearer {u['token']}"}
            body = e.body(u, g, r) if e.body else None
            t0 = time.perf_counter()
            status = "exc"
            size = 0
            try:
                async with client.request(e.method, base + e.path(u, g, r), json=body, headers=headers) as resp:
                    content = await resp.read()
                size = len(content)
                status = str(resp.status)
                ok = 200 <= resp.status < 300
            except Exception as exc:
                status = type(exc).__name__
                ok = False
            t1 = time.perf_counter()
            # Counted when it completes inside the measured window (or within the
            # client time-out after it), whenever it started: a request slower than
            # the warm-up still shows up with its full latency instead of vanishing.
            if t1 >= t_measure:
                s = samples[e.key]
                s.lat.append(t1 - t0)
                s.statuses[status] = s.statuses.get(status, 0) + 1
                s.bytes += size
                if not ok:
                    s.errors += 1

    await asyncio.gather(*(vu(i) for i in range(n)))
    elapsed = max(time.perf_counter() - t_measure, duration)
    for s in samples.values():
        s.elapsed = elapsed  # type: ignore[attr-defined]
    return samples


def summarise(e: Endpoint, n: int, s: Sample) -> dict[str, Any]:
    count = len(s.lat)
    elapsed = getattr(s, "elapsed", 1.0)
    p95 = pct(s.lat, 95)
    return {
        "endpoint": e.key,
        "class": e.cls,
        "method": e.method,
        "note": e.note,
        "concurrency": n,
        "requests": count,
        "errors": s.errors,
        "error_rate": round(s.errors / count, 4) if count else None,
        "statuses": s.statuses,
        "throughput_rps": round(count / elapsed, 2),
        "p50_ms": round(pct(s.lat, 50) * 1000, 1) if count else None,
        "p95_ms": round(p95 * 1000, 1) if count else None,
        "p99_ms": round(pct(s.lat, 99) * 1000, 1) if count else None,
        "max_ms": round(max(s.lat) * 1000, 1) if count else None,
        "mean_ms": round(statistics.fmean(s.lat) * 1000, 1) if count else None,
        "avg_bytes": int(s.bytes / count) if count else None,
        "target_s": CLASS_TARGET[e.cls],
        "p95_within_target": (p95 is not None and p95 <= CLASS_TARGET[e.cls] and s.errors == 0),
    }


def to_markdown(rows: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    out = [f"# 压测结果 {meta['started_at']}", "", "```", json.dumps(meta, ensure_ascii=False, indent=1), "```", ""]
    for cls in CLASS_TARGET:
        sub = [r for r in rows if r["class"] == cls]
        if not sub:
            continue
        out += [f"## {cls}（目标 ≤ {CLASS_TARGET[cls]:g} 秒）", "",
                "| 接口 | 并发 | 请求数 | 错误率 | 吞吐 (次/秒) | p50 (ms) | p95 (ms) | p99 (ms) | p95 达标 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|:---:|"]
        for r in sub:
            er = "—" if r["error_rate"] is None else f"{r['error_rate'] * 100:.2f}%"
            out.append(
                f"| {r['endpoint']} | {r['concurrency']} | {r['requests']} | {er} | {r['throughput_rps']} | "
                f"{r['p50_ms']} | {r['p95_ms']} | {r['p99_ms']} | {'是' if r['p95_within_target'] else '否'} |"
            )
        out.append("")
    return "\n".join(out)


async def main_async(a: argparse.Namespace) -> None:
    g = json.loads(Path(a.targets).read_text(encoding="utf-8"))
    eps = [e for e in ENDPOINTS if (not a.only or e.key in a.only) and (not a.cls or e.cls in a.cls)]
    levels = [int(x) for x in a.levels.split(",")]
    g["_base"] = a.base.rstrip("/")
    meta = {
        "started_at": datetime.now(UTC).isoformat(),
        "base": a.base,
        "mode": a.mode,
        "levels": levels,
        "warmup_s": a.warmup,
        "duration_s": a.duration,
        "timeout_s": a.timeout,
        "bench_users": len(g["users"]),
        "client_host": platform.platform(),
    }
    rows: list[dict[str, Any]] = []
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    connector = aiohttp.TCPConnector(limit=max(levels) + 10, limit_per_host=max(levels) + 10)
    timeout = aiohttp.ClientTimeout(total=a.timeout)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False) as client:
        groups = [[e] for e in eps] if a.mode == "isolated" else [eps]
        for grp, n in itertools.product(groups, levels) if a.order == "level-inner" else (
            (grp, n) for n in levels for grp in groups
        ):
            label = grp[0].key if len(grp) == 1 else f"mixed({len(grp)})"
            samples = await run_level(client, grp, g, n, a.warmup, a.duration, seed=n)
            for e in grp:
                row = summarise(e, n, samples[e.key])
                if a.mode == "mixed":
                    row["mode"] = "mixed"
                rows.append(row)
                print(f"{label:32s} c={n:<4d} {e.key:30s} n={row['requests']:<6d} err={row['errors']:<4d} "
                      f"p50={row['p50_ms']} p95={row['p95_ms']} p99={row['p99_ms']} rps={row['throughput_rps']}",
                      flush=True)
            meta["finished_at"] = datetime.now(UTC).isoformat()
            out.with_suffix(".json").write_text(json.dumps({"meta": meta, "rows": rows}, ensure_ascii=False, indent=1),
                                                encoding="utf-8")
            if a.pause:
                await asyncio.sleep(a.pause)
    out.with_suffix(".md").write_text(to_markdown(rows, meta), encoding="utf-8")
    print(f"wrote {out.with_suffix('.json')} and {out.with_suffix('.md')}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--targets", help="targets.json written by seed.py targets (required unless --list)")
    p.add_argument("--base", default="http://127.0.0.1:18200")
    p.add_argument("--levels", default="1,10,50,100")
    p.add_argument("--warmup", type=float, default=3.0)
    p.add_argument("--duration", type=float, default=15.0)
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--pause", type=float, default=1.0, help="seconds of idle between runs")
    p.add_argument("--mode", choices=["isolated", "mixed"], default="isolated")
    p.add_argument("--order", choices=["level-inner", "level-outer"], default="level-inner")
    p.add_argument("--only", nargs="*", help="endpoint keys to run")
    p.add_argument("--cls", nargs="*", help="classes to run: 界面操作 查询 报表")
    p.add_argument("--list", action="store_true", help="print the endpoint table and exit")
    p.add_argument("--out", default="scripts/loadtest/out/results")
    a = p.parse_args()
    if a.list:
        for e in ENDPOINTS:
            print(f"{e.cls}\t{e.key}\t{e.method}\t{e.note}")
        return
    if not a.targets:
        p.error("--targets is required")
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
