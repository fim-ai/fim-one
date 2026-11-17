"""Knowledge base documents limited to departments and people.

A document of a knowledge base can be limited to some departments (each with
its subtree) and some people. The limit applies to the person a search is
for: whoever chats with an agent the knowledge base is bound to, runs a
workflow that reads it, or uses an embedded chat or an API key; never the
agent's owner on their behalf. Covered here:

- the rule itself (:mod:`fim_one.rag.document_access`);
- the vector store filters before it searches, so a limited document does
  not use up ``top_k`` (dense and full-text);
- ``KnowledgeBaseManager.retrieve`` with a real store, for the owner, a
  member of a listed department or of one below it, a listed person, a
  stranger and an unknown viewer, and with ids that no longer exist;
- the retrieval tools, the grounding pipeline and the workflow step pass the
  person the search is for, and chat builds the tools for the caller;
- the owner's endpoint: setting, clearing, validation, the audit record,
  and the scope on the document list.

Runs on SQLite, and on PostgreSQL too when ``FIM_TEST_PG_URL`` is set.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, update

from fim_one.db.models import User
from fim_one.db.models.knowledge_base import KBDocument, KnowledgeBase
from fim_one.db.models.organization import Organization, OrgMembership, OrgUnit, OrgUnitMember
from fim_one.rag.base import Document
from fim_one.rag.document_access import (
    hidden_document_ids,
    normalize_scope,
    unknown_scope_entries,
    scope_admits,
    scope_entries,
    viewer_unit_ids,
)
from fim_one.rag.manager import KnowledgeBaseManager
from tests.audit.harness import World, backends, world  # noqa: F401


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _id() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


class TestRule:
    def test_no_scope_admits_everyone_and_nobody_known(self) -> None:
        assert scope_admits(None, viewer_id="x", owner_id="o", viewer_units=())
        assert scope_admits(None, viewer_id=None, owner_id="o", viewer_units=())

    def test_a_scope_admits_the_owner_a_listed_person_and_a_listed_unit(self) -> None:
        scope = {"unit_ids": ["eng"], "user_ids": ["carol"]}
        assert scope_admits(scope, viewer_id="o", owner_id="o", viewer_units=())
        assert scope_admits(
            scope, viewer_id="carol", owner_id="o", viewer_units=(), viewer_in_owner_org=True
        )
        # A listed person who is no longer in any of the owner's organizations.
        assert not scope_admits(scope, viewer_id="carol", owner_id="o", viewer_units=())
        assert scope_admits(scope, viewer_id="dave", owner_id="o", viewer_units={"eng"})
        assert not scope_admits(scope, viewer_id="dave", owner_id="o", viewer_units={"sales"})
        assert not scope_admits(scope, viewer_id=None, owner_id="o", viewer_units={"eng"})

    @pytest.mark.parametrize("stored", [[], "eng", {"unit_ids": "eng"}, {"other": 1}, 5])
    def test_a_scope_that_cannot_be_read_admits_only_the_owner(self, stored: Any) -> None:
        assert scope_entries(stored) is not None
        assert scope_admits(stored, viewer_id="o", owner_id="o", viewer_units=())
        assert not scope_admits(stored, viewer_id="eng", owner_id="o", viewer_units={"eng"})

    def test_normalizing_drops_duplicates_and_keeps_an_empty_scope(self) -> None:
        owner_only = {"unit_ids": [], "user_ids": []}
        assert normalize_scope([], []) == owner_only
        assert normalize_scope(["", ""], [""]) == owner_only
        assert not scope_admits(owner_only, viewer_id="x", owner_id="o", viewer_units={"eng"})
        assert normalize_scope(["a", "a", "b"], ["u", "u"]) == {
            "unit_ids": ["a", "b"],
            "user_ids": ["u"],
        }


# ---------------------------------------------------------------------------
# Fixtures on the application's database
# ---------------------------------------------------------------------------


async def _unit(world: World, org: Organization, by: User, name: str, parent: str | None = None) -> str:
    body: dict[str, Any] = {"name": name}
    if parent:
        body["parent_id"] = parent
    resp = await world.call("POST", f"/api/orgs/{org.id}/units", by=by, json=body)
    return str(resp.json()["data"]["id"])


async def _place(world: World, org: Organization, by: User, member: User, unit: str | None) -> None:
    await world.call(
        "PUT", f"/api/orgs/{org.id}/members/{member.id}/unit", by=by, json={"unit_id": unit}
    )


class _Tree:
    """``alice`` owns the knowledge base and the organization ``Acme``.

    Departments ``HQ`` > ``Engineering`` > ``Backend``, and ``Sales`` under
    ``HQ``. ``bob`` is placed in Backend, ``carol`` in Sales, ``dave`` in
    none; ``erin`` is in no organization of alice's.
    """

    def __init__(self) -> None:
        self.ids: dict[str, str] = {}
        self.users: dict[str, User] = {}

    async def build(self, world: World) -> _Tree:
        for name in ("alice", "bob", "carol", "dave", "erin"):
            self.users[name] = await world.user(name)
        alice = self.users["alice"]
        self.org = await world.org("Acme", alice)
        await world.add(
            *(
                OrgMembership(org_id=self.org.id, user_id=self.users[n].id, role="member")
                for n in ("bob", "carol", "dave")
            )
        )
        hq = await _unit(world, self.org, alice, "HQ")
        eng = await _unit(world, self.org, alice, "Engineering", hq)
        backend = await _unit(world, self.org, alice, "Backend", eng)
        sales = await _unit(world, self.org, alice, "Sales", hq)
        self.ids.update(hq=hq, eng=eng, backend=backend, sales=sales)
        await _place(world, self.org, alice, self.users["bob"], backend)
        await _place(world, self.org, alice, self.users["carol"], sales)
        self.kb = KnowledgeBase(id=_id(), user_id=alice.id, name="Policies")
        self.open_doc = KBDocument(
            id=_id(), kb_id=self.kb.id, filename="open.md", file_path="x", file_type="md", status="ready"
        )
        self.secret_doc = KBDocument(
            id=_id(),
            kb_id=self.kb.id,
            filename="salaries.md",
            file_path="y",
            file_type="md",
            status="ready",
        )
        await world.add(self.kb)
        await world.add(self.open_doc, self.secret_doc)
        return self

    def __getitem__(self, name: str) -> User:
        return self.users[name]


async def _limit_secret(world: World, tree: _Tree, scope: dict[str, Any] | None) -> None:
    async with world.factory() as db:
        row = await db.get(KBDocument, tree.secret_doc.id)
        assert row is not None
        row.access_scope = scope
        await db.commit()


async def _hidden(world: World, tree: _Tree, viewer: str | None) -> frozenset[str]:
    async with world.factory() as db:
        return await hidden_document_ids(
            db, tree.kb.id, owner_id=tree["alice"].id, viewer_id=viewer
        )


class TestWhoIsHiddenFrom:
    async def test_with_no_limit_nothing_is_hidden_from_anyone(self, world: World) -> None:
        tree = await _Tree().build(world)
        for name in ("alice", "bob", "erin"):
            assert await _hidden(world, tree, tree[name].id) == frozenset()
        assert await _hidden(world, tree, None) == frozenset()

    async def test_a_department_reaches_its_subtree_and_nobody_else(self, world: World) -> None:
        tree = await _Tree().build(world)
        await _limit_secret(world, tree, {"unit_ids": [tree.ids["eng"]], "user_ids": []})
        secret = frozenset({tree.secret_doc.id})
        # bob is in Backend, below Engineering.
        assert await _hidden(world, tree, tree["bob"].id) == frozenset()
        for name in ("carol", "dave", "erin"):
            assert await _hidden(world, tree, tree[name].id) == secret, name
        assert await _hidden(world, tree, None) == secret
        assert await _hidden(world, tree, tree["alice"].id) == frozenset()

    async def test_a_listed_person_is_reached_while_in_an_owner_organization(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        secret = frozenset({tree.secret_doc.id})
        await _limit_secret(
            world, tree, {"unit_ids": [], "user_ids": [tree["dave"].id, tree["erin"].id]}
        )
        # dave is in Acme but in no department.
        assert await _hidden(world, tree, tree["dave"].id) == frozenset()
        # erin is in no organization of alice's.
        assert await _hidden(world, tree, tree["erin"].id) == secret
        assert await _hidden(world, tree, tree["bob"].id) == secret
        async with world.factory() as db:
            await db.execute(
                delete(OrgMembership).where(
                    OrgMembership.org_id == tree.org.id, OrgMembership.user_id == tree["dave"].id
                )
            )
            await db.commit()
        assert await _hidden(world, tree, tree["dave"].id) == secret

    async def test_moving_a_member_out_of_the_department_hides_the_document(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        await _limit_secret(world, tree, {"unit_ids": [tree.ids["eng"]], "user_ids": []})
        await _place(world, tree.org, tree["alice"], tree["bob"], tree.ids["sales"])
        assert await _hidden(world, tree, tree["bob"].id) == frozenset({tree.secret_doc.id})

    async def test_an_id_that_no_longer_exists_admits_nobody(self, world: World) -> None:
        tree = await _Tree().build(world)
        await _limit_secret(world, tree, {"unit_ids": [_id()], "user_ids": [_id()]})
        for name in ("bob", "carol", "dave"):
            assert await _hidden(world, tree, tree[name].id) == frozenset({tree.secret_doc.id})
        assert await _hidden(world, tree, tree["alice"].id) == frozenset()

    async def test_the_units_of_a_member_are_their_department_and_those_above(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        async with world.factory() as db:
            units = await viewer_unit_ids(db, tree["bob"].id)
            none = await viewer_unit_ids(db, tree["dave"].id)
        assert units == {tree.ids["hq"], tree.ids["eng"], tree.ids["backend"]}
        assert none == frozenset()


async def _group(
    world: World, tree: _Tree, kind: str, members: list[str], parent: str | None = None
) -> str:
    """A ``group`` or ``workspace`` of Acme listing *members*."""
    uid = _id()
    path, depth = f"/{uid}/", 1
    if parent:
        async with world.factory() as db:
            above = await db.get(OrgUnit, parent)
            assert above is not None
            path, depth = f"{above.path}{uid}/", above.depth + 1
    await world.add(
        OrgUnit(
            id=uid, org_id=tree.org.id, name=kind, unit_type=kind, path=path, depth=depth, parent_id=parent
        )
    )
    await world.add(
        *(OrgUnitMember(org_id=tree.org.id, unit_id=uid, user_id=tree[m].id) for m in members)
    )
    return uid


async def _deactivate(world: World, unit_id: str) -> None:
    async with world.factory() as db:
        await db.execute(update(OrgUnit).where(OrgUnit.id == unit_id).values(is_active=False))
        await db.commit()


class TestGroupsWorkspacesAndInactiveUnits:
    async def test_a_group_member_is_reached(self, world: World) -> None:
        tree = await _Tree().build(world)
        gid = await _group(world, tree, "group", ["dave"])
        await _limit_secret(world, tree, {"unit_ids": [gid], "user_ids": []})
        assert await _hidden(world, tree, tree["dave"].id) == frozenset()
        assert await _hidden(world, tree, tree["bob"].id) == frozenset({tree.secret_doc.id})

    async def test_a_workspace_member_is_reached_and_the_department_above_is_not(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        wid = await _group(world, tree, "workspace", ["carol"], parent=tree.ids["eng"])
        await _limit_secret(world, tree, {"unit_ids": [wid], "user_ids": []})
        assert await _hidden(world, tree, tree["carol"].id) == frozenset()
        # bob is in Engineering's subtree but not listed by the workspace.
        assert await _hidden(world, tree, tree["bob"].id) == frozenset({tree.secret_doc.id})

    async def test_a_group_member_who_left_the_organization_is_not_reached(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        gid = await _group(world, tree, "group", ["dave"])
        async with world.factory() as db:
            await db.execute(
                delete(OrgMembership).where(
                    OrgMembership.org_id == tree.org.id, OrgMembership.user_id == tree["dave"].id
                )
            )
            await db.commit()
        await _limit_secret(world, tree, {"unit_ids": [gid], "user_ids": []})
        assert await _hidden(world, tree, tree["dave"].id) == frozenset({tree.secret_doc.id})

    async def test_an_inactive_department_or_group_reaches_nobody(self, world: World) -> None:
        tree = await _Tree().build(world)
        gid = await _group(world, tree, "group", ["dave"])
        await _deactivate(world, tree.ids["eng"])
        await _deactivate(world, gid)
        await _limit_secret(world, tree, {"unit_ids": [tree.ids["eng"], gid], "user_ids": []})
        for name in ("bob", "dave"):
            assert await _hidden(world, tree, tree[name].id) == frozenset({tree.secret_doc.id}), name

    async def test_choosing_accepts_groups_and_refuses_inactive_units(self, world: World) -> None:
        tree = await _Tree().build(world)
        gid = await _group(world, tree, "group", ["dave"])
        await _deactivate(world, tree.ids["sales"])
        async with world.factory() as db:
            bad = await unknown_scope_entries(
                db, owner_id=tree["alice"].id, unit_ids=[gid, tree.ids["sales"]], user_ids=[]
            )
        assert bad == ([tree.ids["sales"]], [])


# ---------------------------------------------------------------------------
# Retrieval with the real vector store
# ---------------------------------------------------------------------------


class _Embedding:
    """``secret`` texts sit on the query's vector, the others further away."""

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    async def embed_query(self, query: str) -> list[float]:
        return [1.0, 0, 0, 0]

    @staticmethod
    def _vec(text: str) -> list[float]:
        return [1.0, 0, 0, 0] if "secret" in text else [0.5, 0.5, 0, 0]


async def _store_with_documents(tmp_path: Path, tree: _Tree) -> Any:
    from fim_one.rag.store.lancedb import LanceDBVectorStore

    store = LanceDBVectorStore(base_dir=str(tmp_path / "vs"), embedding_dim=4)
    embedding = _Embedding()
    # The secret chunks rank first on either score: on the query's vector,
    # and with the word searched for twice.
    for doc, pattern in (
        (tree.secret_doc, "secret salary handbook {i} handbook"),
        (tree.open_doc, "leave policy for staff {i} handbook"),
    ):
        texts = [pattern.format(i=i) for i in range(6)]
        await store.add_documents(
            texts,
            await embedding.embed_texts(texts),
            [{"source": doc.filename, "chunk_index": i} for i in range(len(texts))],
            kb_id=tree.kb.id,
            user_id=tree["alice"].id,
            document_id=doc.id,
        )
    return store


def _documents_of(found: list[Document]) -> set[str]:
    return {str(d.metadata.get("document_id")) for d in found}


@pytest.fixture()
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The retrieval records searches queue, kept here instead of written.

    Written in the background they would still hold a connection when the
    test's database is dropped.
    """
    from fim_one.rag import manager as manager_module

    found: list[dict[str, Any]] = []
    monkeypatch.setattr(manager_module, "_queue_record", lambda **r: found.append(r))
    return found


@pytest.mark.usefixtures("recorded")
class TestRetrieval:
    @pytest.mark.parametrize("mode", ["dense", "fts", "hybrid"])
    async def test_a_limited_document_is_left_out_without_shrinking_the_results(
        self, world: World, tmp_path: Path, mode: str
    ) -> None:
        tree = await _Tree().build(world)
        store = await _store_with_documents(tmp_path, tree)
        manager = KnowledgeBaseManager(store=store, embedding=cast(Any, _Embedding()))
        await _limit_secret(world, tree, {"unit_ids": [tree.ids["eng"]], "user_ids": []})
        owner = tree["alice"].id

        async def search(viewer: str | None) -> list[Document]:
            return await manager.retrieve(
                "handbook", kb_id=tree.kb.id, user_id=owner, top_k=4, mode=mode, viewer_id=viewer
            )

        # The secret chunks rank first for anyone who may see them.
        assert tree.secret_doc.id in _documents_of(await search(owner))
        assert tree.secret_doc.id in _documents_of(await search(tree["bob"].id))
        for viewer in (tree["carol"].id, tree["erin"].id, None):
            found = await search(viewer)
            assert _documents_of(found) == {tree.open_doc.id}
            # Filtered before the search: still four results.
            assert len(found) == 4

    async def test_clearing_the_limit_opens_the_document_again(
        self, world: World, tmp_path: Path
    ) -> None:
        tree = await _Tree().build(world)
        store = await _store_with_documents(tmp_path, tree)
        manager = KnowledgeBaseManager(store=store, embedding=cast(Any, _Embedding()))
        await _limit_secret(world, tree, {"unit_ids": [], "user_ids": [tree["bob"].id]})
        found = await manager.retrieve(
            "salary", kb_id=tree.kb.id, user_id=tree["alice"].id, mode="dense", viewer_id=tree["carol"].id
        )
        assert tree.secret_doc.id not in _documents_of(found)
        await _limit_secret(world, tree, None)
        found = await manager.retrieve(
            "salary", kb_id=tree.kb.id, user_id=tree["alice"].id, mode="dense", viewer_id=tree["carol"].id
        )
        assert tree.secret_doc.id in _documents_of(found)

    async def test_a_chunk_the_store_returns_anyway_is_dropped(self, world: World) -> None:
        tree = await _Tree().build(world)
        await _limit_secret(world, tree, {"unit_ids": [], "user_ids": [tree["bob"].id]})
        store = MagicMock()
        leaked = [
            Document(content="s", metadata={"document_id": tree.secret_doc.id}, score=0.9),
            Document(content="o", metadata={"document_id": tree.open_doc.id}, score=0.5),
            Document(content="?", metadata={}, score=0.4),
        ]
        store.vector_search = AsyncMock(return_value=leaked)
        manager = KnowledgeBaseManager(store=store, embedding=cast(Any, _Embedding()))
        found = await manager.retrieve(
            "q", kb_id=tree.kb.id, user_id=tree["alice"].id, mode="dense", viewer_id=tree["carol"].id
        )
        assert [d.content for d in found] == ["o"]
        assert store.vector_search.await_args.kwargs["exclude_document_ids"] == frozenset(
            {tree.secret_doc.id}
        )

    async def test_the_retrieval_record_counts_only_what_the_viewer_got(
        self, world: World, tmp_path: Path, recorded: list[dict[str, Any]]
    ) -> None:
        tree = await _Tree().build(world)
        store = await _store_with_documents(tmp_path, tree)
        manager = KnowledgeBaseManager(store=store, embedding=cast(Any, _Embedding()))
        # Every chunk of the knowledge base is in the limited document.
        await _limit_secret(world, tree, {"unit_ids": [], "user_ids": [tree["bob"].id]})
        async with world.factory() as db:
            row = await db.get(KBDocument, tree.open_doc.id)
            assert row is not None
            row.access_scope = {"unit_ids": [], "user_ids": [tree["bob"].id]}
            await db.commit()
        found = await manager.retrieve(
            "handbook", kb_id=tree.kb.id, user_id=tree["alice"].id, mode="fts", viewer_id=tree["carol"].id
        )
        assert found == []
        assert recorded[-1]["documents"] == []


# ---------------------------------------------------------------------------
# Who the search is for, at each entry
# ---------------------------------------------------------------------------


def _manager_mock() -> MagicMock:
    manager = MagicMock()
    manager.retrieve = AsyncMock(return_value=[])
    return manager


class TestThePersonTheSearchIsFor:
    async def test_the_simple_tool_searches_the_owner_store_for_the_caller(self) -> None:
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        manager = _manager_mock()
        tool = KBRetrieveTool(user_id="caller", kb_ids=["kb"], kb_owner_map={"kb": "owner"})
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager):
            await tool.run(query="q")
        kwargs = manager.retrieve.await_args.kwargs
        assert (kwargs["user_id"], kwargs["viewer_id"]) == ("owner", "caller")

    async def test_a_tool_built_for_nobody_has_no_viewer(self) -> None:
        from fim_one.core.tool.builtin.kb_retrieve import KBRetrieveTool

        manager = _manager_mock()
        tool = KBRetrieveTool(kb_ids=["kb"], kb_owner_map={"kb": "owner"})
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager), patch.dict(
            "os.environ", {"_TOOL_USER_ID": "someone"}
        ):
            await tool.run(query="q")
        assert manager.retrieve.await_args.kwargs["viewer_id"] is None

    async def test_the_grounded_tool_passes_the_caller_through_the_pipeline(self) -> None:
        from fim_one.core.tool.builtin.grounded_retrieve import GroundedRetrieveTool

        ground = AsyncMock(side_effect=RuntimeError("stop"))
        tool = GroundedRetrieveTool(kb_ids=["kb"], user_id="caller", kb_owner_map={"kb": "owner"})
        with (
            patch("fim_one.web.deps.get_kb_manager", return_value=_manager_mock()),
            patch("fim_one.web.deps.get_embedding", return_value=MagicMock()),
            patch("fim_one.web.deps.get_fast_llm", return_value=MagicMock()),
            patch("fim_one.rag.grounding.GroundingPipeline.ground", ground),
        ):
            await tool.run(query="q")
        assert ground.await_args.kwargs["viewer_id"] == "caller"

    async def test_the_grounding_pipeline_retrieves_for_the_viewer(self) -> None:
        from fim_one.rag.grounding import GroundingPipeline

        manager = _manager_mock()
        pipeline = GroundingPipeline(
            kb_manager=manager, embedding=MagicMock(), llm=MagicMock(), config={"top_k": 3}
        )
        await pipeline._multi_kb_retrieve(
            "q", ["kb"], "caller", kb_owner_map={"kb": "owner"}, viewer_id="caller"
        )
        kwargs = manager.retrieve.await_args.kwargs
        assert (kwargs["user_id"], kwargs["viewer_id"]) == ("owner", "caller")

    async def test_a_workflow_step_retrieves_for_the_runner_not_the_author(
        self, world: World
    ) -> None:
        from fim_one.core.assembly.principal import Binding, CallContext, provisional_principal
        from fim_one.core.workflow.nodes import KnowledgeRetrievalExecutor
        from fim_one.core.workflow.types import ExecutionContext, NodeType, WorkflowNodeDef
        from fim_one.core.workflow.variable_store import VariableStore

        tree = await _Tree().build(world)
        author, runner = tree["alice"].id, tree["carol"].id
        context = ExecutionContext(
            run_id="r",
            user_id=runner,
            workflow_id="w",
            call_context=CallContext(
                principal=provisional_principal(runner),
                binding=Binding(kind="workflow", id="w", owner_id=author),
                entry="run_workflow",
            ),
        )
        node = WorkflowNodeDef(
            id="kb1",
            type=NodeType.KNOWLEDGE_RETRIEVAL,
            data={"kb_ids": [tree.kb.id], "query_template": "leave"},
        )
        manager = _manager_mock()
        with patch("fim_one.web.deps.get_kb_manager", return_value=manager):
            await KnowledgeRetrievalExecutor().execute(node, VariableStore(), context)
        kwargs = manager.retrieve.await_args.kwargs
        assert (kwargs["user_id"], kwargs["viewer_id"]) == (author, runner)

    async def test_chat_builds_the_bound_tool_for_the_caller(self, world: World) -> None:
        from fim_one.web.api.chat import _resolve_tools

        tree = await _Tree().build(world)
        agent_cfg = {
            "agent_id": _id(),
            "owner_user_id": tree["alice"].id,
            "kb_ids": [tree.kb.id],
            "grounding_config": {"retrieval_mode": "simple"},
        }
        tools = await _resolve_tools(agent_cfg, None, user_id=tree["carol"].id)
        tool = tools.get("kb_retrieve")
        assert tool is not None
        assert getattr(tool, "_user_id") == tree["carol"].id
        assert getattr(tool, "_kb_owner_map") == {tree.kb.id: tree["alice"].id}


# ---------------------------------------------------------------------------
# The owner's endpoint
# ---------------------------------------------------------------------------


def _path(tree: _Tree, doc: KBDocument | None = None) -> str:
    return f"/api/knowledge-bases/{tree.kb.id}/documents/{(doc or tree.secret_doc).id}/access"


class TestSettingTheScope:
    async def test_the_owner_limits_a_document_and_it_is_recorded(self, world: World) -> None:
        tree = await _Tree().build(world)
        body = {"unit_ids": [tree.ids["eng"], tree.ids["eng"]], "user_ids": [tree["dave"].id]}
        resp = await world.call("PUT", _path(tree), by=tree["alice"], json=body)
        data = resp.json()["data"]
        assert data["access_scope"] == {"unit_ids": [tree.ids["eng"]], "user_ids": [tree["dave"].id]}
        row = await world.get(KBDocument, tree.secret_doc.id)
        assert row.access_scope == data["access_scope"]
        (event,) = await world.events("kb.document_access_update")
        assert event.target_type == "kb_document"
        assert event.target_id == tree.secret_doc.id
        assert event.target_label == "salaries.md"
        assert event.changes == {
            "limited": {"from": False, "to": True},
            "unit_ids": {"from": None, "to": tree.ids["eng"]},
            "user_ids": {"from": None, "to": tree["dave"].id},
        }

        listed = await world.call(
            "GET", f"/api/knowledge-bases/{tree.kb.id}/documents", by=tree["alice"]
        )
        scopes = {d["id"]: d["access_scope"] for d in listed.json()["items"]}
        assert scopes == {tree.open_doc.id: None, tree.secret_doc.id: data["access_scope"]}

    async def test_empty_lists_leave_the_owner_only_and_delete_removes_the_limit(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        alice = tree["alice"]
        limit = {"unit_ids": [tree.ids["sales"]], "user_ids": []}
        await world.call("PUT", _path(tree), by=alice, json=limit)
        await world.call("PUT", _path(tree), by=alice, json=limit)
        assert len(await world.events("kb.document_access_update")) == 1
        resp = await world.call("PUT", _path(tree), by=alice, json={"unit_ids": [], "user_ids": []})
        owner_only = {"unit_ids": [], "user_ids": []}
        assert resp.json()["data"]["access_scope"] == owner_only
        assert await _hidden(world, tree, tree["carol"].id) == frozenset({tree.secret_doc.id})
        narrowed = (await world.events("kb.document_access_update"))[-1]
        assert narrowed.changes == {"unit_ids": {"from": tree.ids["sales"], "to": None}}

        resp = await world.call("DELETE", _path(tree), by=alice)
        assert resp.json()["data"]["access_scope"] is None
        assert (await world.get(KBDocument, tree.secret_doc.id)).access_scope is None
        removed = (await world.events("kb.document_access_update"))[-1]
        assert removed.changes == {"limited": {"from": True, "to": False}}
        # Removing again changes nothing and records nothing.
        await world.call("DELETE", _path(tree), by=alice)
        assert len(await world.events("kb.document_access_update")) == 3
        await world.call("DELETE", _path(tree), by=tree["bob"], expect=404)

    async def test_only_the_owner_may_set_it(self, world: World) -> None:
        tree = await _Tree().build(world)
        body = {"unit_ids": [], "user_ids": [tree["bob"].id]}
        await world.call("PUT", _path(tree), by=tree["bob"], json=body, expect=404)
        await world.call("PUT", _path(tree), json=body, expect=401)
        other = KBDocument(
            id=_id(), kb_id=_id(), filename="x", file_path="x", file_type="md"
        )
        await world.call(
            "PUT",
            f"/api/knowledge-bases/{tree.kb.id}/documents/{other.id}/access",
            by=tree["alice"],
            json=body,
            expect=404,
        )
        assert await world.events("kb.document_access_update") == []

    async def test_departments_and_people_outside_the_owner_organizations_are_refused(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        erin = tree["erin"]
        elsewhere = await world.org("Elsewhere", erin)
        foreign_unit = await _unit(world, elsewhere, erin, "Ops")
        for body in (
            {"unit_ids": [foreign_unit], "user_ids": []},
            {"unit_ids": [], "user_ids": [erin.id]},
            {"unit_ids": [_id()], "user_ids": []},
        ):
            resp = await world.call("PUT", _path(tree), by=tree["alice"], json=body, expect=400)
            assert resp.json()["error_code"] == "invalid_access_scope"
        assert (await world.get(KBDocument, tree.secret_doc.id)).access_scope is None
        # The owner may list themselves.
        await world.call(
            "PUT", _path(tree), by=tree["alice"], json={"unit_ids": [], "user_ids": [tree["alice"].id]}
        )

    async def test_ids_already_in_the_limit_are_kept_when_they_no_longer_qualify(
        self, world: World
    ) -> None:
        tree = await _Tree().build(world)
        gone = _id()
        await _limit_secret(world, tree, {"unit_ids": [gone], "user_ids": []})
        body = {"unit_ids": [gone], "user_ids": [tree["bob"].id]}
        resp = await world.call("PUT", _path(tree), by=tree["alice"], json=body)
        assert resp.json()["data"]["access_scope"] == {"unit_ids": [gone], "user_ids": [tree["bob"].id]}

    async def test_the_lists_are_bounded(self, world: World) -> None:
        tree = await _Tree().build(world)
        too_many = {"unit_ids": [_id() for _ in range(101)], "user_ids": []}
        await world.call("PUT", _path(tree), by=tree["alice"], json=too_many, expect=422)
        too_long = {"unit_ids": ["x" * 37], "user_ids": []}
        await world.call("PUT", _path(tree), by=tree["alice"], json=too_long, expect=422)
