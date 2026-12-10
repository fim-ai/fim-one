"""Who may download and preview a conversation's artifacts, and how previews are served.

- Download and preview need the owner's credentials, or a short-lived link
  bound to one artifact; another user, a link for another artifact, an
  expired link and no credentials are refused.
- HTML and SVG previews carry a ``sandbox`` CSP; Word, Excel and
  PowerPoint files are converted to Markdown.
- An embedded session reads artifacts of its own conversations only.
- Artifact kinds and media types are known without the system MIME table.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest

from fim_one.core.tool import artifact_utils
from fim_one.db.models import Conversation
from fim_one.web.api import artifacts
from fim_one.web.auth import ALGORITHM, SECRET_KEY
from fim_one.web.api_key_scopes import required_scope
from fim_one.web.embed import embed_routes_allow
from tests.audit.harness import World, world  # noqa: F401


@pytest.fixture()
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "uploads"
    monkeypatch.setattr(artifacts, "UPLOAD_ROOT", root)
    return root


def _store(uploads: Path, cid: str, name: str, data: bytes, aid: str = "a1b2c3") -> str:
    d = uploads / "conversations" / cid / "artifacts"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{aid}_{name}").write_bytes(data)
    return f"/api/conversations/{cid}/artifacts/{aid}"


async def _conv(world: World, user: Any, cid: str = "conv1", **kw: Any) -> str:
    await world.add(Conversation(id=cid, user_id=user.id, title="t", mode="react", **kw))
    return cid


def _docx() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("Quarterly report", 1)
    d.add_paragraph("Revenue grew.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _xlsx() -> bytes:
    import importlib

    openpyxl: Any = importlib.import_module("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["region", "sales"])
    ws.append(["north", 42])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    from pptx import Presentation

    p = Presentation()
    slide = p.slides.add_slide(p.slide_layouts[1])
    slide.shapes.title.text = "Roadmap slide"
    buf = io.BytesIO()
    p.save(buf)
    return buf.getvalue()


class TestKinds:
    @pytest.mark.parametrize(
        ("name", "kind"),
        [
            ("a.docx", "document"), ("a.xlsx", "spreadsheet"), ("a.pptx", "presentation"),
            ("a.html", "html"), ("chart.png", "image"), ("chart.svg", "image"),
            ("a.csv", "text"), ("a.bin", "file"),
        ],
    )
    def test_kind(self, name: str, kind: str) -> None:
        assert artifact_utils.artifact_kind(name, artifact_utils.guess_mime(name)) == kind

    def test_office_types_without_the_system_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import mimetypes

        monkeypatch.setattr(mimetypes, "guess_type", lambda *_a, **_k: (None, None))
        assert artifact_utils.guess_mime("r.xlsx").endswith("spreadsheetml.sheet")
        assert artifact_utils.guess_mime("r.docx").endswith("wordprocessingml.document")
        assert artifact_utils.guess_mime("r.pptx").endswith("presentationml.presentation")

    def test_conversation_total_is_capped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        work = tmp_path / "work"
        work.mkdir()
        out = tmp_path / "out"
        out.mkdir()
        (out / "old_x.bin").write_bytes(b"x" * 80)
        monkeypatch.setattr(artifact_utils, "MAX_ARTIFACTS_TOTAL", 100)
        (work / "a.txt").write_bytes(b"y" * 15)
        (work / "b.txt").write_bytes(b"z" * 15)
        found = artifact_utils.scan_new_files(work, set(), out)
        assert [a.name for a in found] == ["a.txt"]


@pytest.mark.usefixtures("nested_checkouts")
class TestAccess:
    async def test_owner_downloads_others_cannot(self, world: World, uploads: Path) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "report.html", b"<h1>hi</h1>")

        r = await world.call("GET", url, by=alice)
        assert r.content == b"<h1>hi</h1>"
        assert "attachment" in r.headers["content-disposition"]
        await world.call("GET", url, expect=401)
        await world.call("GET", url, by=bob, expect=404)
        await world.call("GET", f"{url}/preview", by=bob, expect=404)
        await world.call("POST", f"{url}/link", by=bob, expect=404)

    async def test_link_is_bound_to_one_artifact_and_expires(self, world: World, uploads: Path) -> None:
        alice = await world.user("alice")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "chart.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>")
        other = _store(uploads, cid, "other.png", b"\x89PNG", aid="ffff00")

        link = (await world.call("POST", f"{url}/link", by=alice)).json()["data"]
        r = await world.call("GET", link["url"])
        assert r.content.startswith(b"<svg")
        p = await world.call("GET", link["preview_url"])
        assert "sandbox" in p.headers["content-security-policy"]
        assert p.headers["x-content-type-options"] == "nosniff"

        token = link["url"].split("token=")[1]
        await world.call("GET", f"{other}?token={token}", expect=401)

        now = datetime.now(UTC)
        expired = jwt.encode(
            {
                "type": "artifact_link", "sub": alice.id, "cid": cid, "aid": "a1b2c3",
                "iat": now - timedelta(hours=1), "exp": now - timedelta(minutes=1),
            },
            SECRET_KEY, algorithm=ALGORITHM,
        )
        await world.call("GET", f"{url}?token={expired}", expect=401)
        # An access token is not a link token.
        access = world.auth(alice)["Authorization"].split()[1]
        await world.call("GET", f"{url}?token={access}", expect=401)

    async def test_link_stops_working_when_the_conversation_changes_hands(
        self, world: World, uploads: Path
    ) -> None:
        alice = await world.user("alice")
        bob = await world.user("bob")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "a.html", b"x")
        link = (await world.call("POST", f"{url}/link", by=alice)).json()["data"]
        async with world.factory() as db:
            conv = await db.get(Conversation, cid)
            assert conv is not None
            conv.user_id = bob.id
            await db.commit()
        await world.call("GET", link["url"], expect=404)

    async def test_html_preview_is_sandboxed(self, world: World, uploads: Path) -> None:
        alice = await world.user("alice")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "page.html", b"<script>parent.x=1</script>")
        r = await world.call("GET", f"{url}/preview", by=alice)
        csp = r.headers["content-security-policy"]
        assert csp.startswith("sandbox allow-scripts;") and "allow-same-origin" not in csp
        assert "allow-popups" not in csp and "connect-src 'none'" in csp
        assert "https:" not in csp.replace("https://cdnjs.cloudflare.com", "").replace(
            "https://cdn.jsdelivr.net", ""
        ).replace("https://unpkg.com", "")
        assert r.headers["content-type"].startswith("text/html")
        assert "inline" in r.headers["content-disposition"]

    @pytest.mark.parametrize(
        ("name", "make", "text"),
        [
            ("r.docx", _docx, "Quarterly report"),
            ("r.xlsx", _xlsx, "north"),
            ("r.pptx", _pptx, "Roadmap slide"),
        ],
    )
    async def test_office_preview_is_markdown(
        self, world: World, uploads: Path, name: str, make: Any, text: str
    ) -> None:
        alice = await world.user("alice")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, name, make())
        data = (await world.call("GET", f"{url}/preview", by=alice)).json()["data"]
        assert data["format"] == "markdown" and text in data["content"]
        listing = (await world.call("GET", f"/api/conversations/{cid}/artifacts", by=alice)).json()["data"]
        assert listing[0]["previewable"] is True

    async def test_office_preview_limits(
        self, world: World, uploads: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio
        import time

        alice = await world.user("alice")
        cid = await _conv(world, alice)
        artifacts._preview_cache.clear()
        url = _store(uploads, cid, "r.docx", _docx())

        # Cached by content: the second preview does not convert again.
        calls: list[Path] = []
        real = artifacts._office_markdown

        def counting(path: Path) -> str:
            calls.append(path)
            return real(path)

        monkeypatch.setattr(artifacts, "_office_markdown", counting)
        for _ in range(2):
            data = (await world.call("GET", f"{url}/preview", by=alice)).json()["data"]
            assert "Quarterly report" in data["content"]
        assert len(calls) == 1

        # Larger than the preview's unpacked limit: refused.
        artifacts._preview_cache.clear()
        monkeypatch.setattr(artifacts, "_office_markdown", real)
        monkeypatch.setattr(artifacts, "PREVIEW_MAX_UNPACKED_BYTES", 1000)
        await world.call("GET", f"{url}/preview", by=alice, expect=422)

        # Too slow: a timeout, and the slot comes back when the thread ends.
        artifacts._preview_cache.clear()
        def slow(_path: Path) -> str:
            time.sleep(0.5)
            return "x"

        monkeypatch.setattr(artifacts, "_office_markdown", slow)
        monkeypatch.setattr(artifacts, "PREVIEW_TIMEOUT_SECONDS", 0.05)
        await world.call("GET", f"{url}/preview", by=alice, expect=503)
        await asyncio.sleep(0.7)
        assert artifacts._preview_slots._value == artifacts.PREVIEW_CONCURRENCY
        # The conversion that outlived its request is in the cache: asking again finds it.
        data = (await world.call("GET", f"{url}/preview", by=alice)).json()["data"]
        assert data["content"] == "x"

        # Every slot taken: waiting for one is bounded too.
        artifacts._preview_cache.clear()
        for _ in range(artifacts.PREVIEW_CONCURRENCY):
            await artifacts._preview_slots.acquire()
        try:
            await world.call("GET", f"{url}/preview", by=alice, expect=503)
        finally:
            for _ in range(artifacts.PREVIEW_CONCURRENCY):
                artifacts._preview_slots.release()

    async def test_office_preview_fetches_nothing(self, world: World, uploads: Path) -> None:
        import http.server
        import threading
        import zipfile as zf

        hits: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_a: Any) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            src = io.BytesIO(_docx())
            out = io.BytesIO()
            with zf.ZipFile(src) as zin, zf.ZipFile(out, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item)
                    if item.filename == "word/_rels/document.xml.rels":
                        data = data.replace(
                            b"</Relationships>",
                            b'<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/'
                            b'officeDocument/2006/relationships/image" Target="http://127.0.0.1:'
                            + str(srv.server_address[1]).encode()
                            + b'/x.png" TargetMode="External"/></Relationships>',
                        )
                    zout.writestr(item, data)
            alice = await world.user("alice")
            cid = await _conv(world, alice)
            artifacts._preview_cache.clear()
            url = _store(uploads, cid, "ext.docx", out.getvalue())
            await world.call("GET", f"{url}/preview", by=alice)
            assert hits == []
        finally:
            srv.shutdown()

    async def test_damaged_office_file_is_a_422(self, world: World, uploads: Path) -> None:
        alice = await world.user("alice")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "broken.docx", b"not a zip")
        await world.call("GET", f"{url}/preview", by=alice, expect=422)

    async def test_text_has_no_server_preview(self, world: World, uploads: Path) -> None:
        alice = await world.user("alice")
        cid = await _conv(world, alice)
        url = _store(uploads, cid, "notes.txt", b"x")
        await world.call("GET", f"{url}/preview", by=alice, expect=415)


class TestRoutes:
    def test_embed_tokens_may_reach_artifacts(self) -> None:
        base = "/api/conversations/c1/artifacts/a1"
        assert embed_routes_allow("GET", base)
        assert embed_routes_allow("GET", f"{base}/preview")
        assert embed_routes_allow("POST", f"{base}/link")
        assert not embed_routes_allow("GET", "/api/conversations/c1/artifacts")

    def test_chat_scoped_keys_may_reach_artifacts(self) -> None:
        base = "/api/conversations/c1/artifacts/a1"
        assert required_scope("GET", base) == "chat"
        assert required_scope("GET", f"{base}/preview") == "chat"
        assert required_scope("POST", f"{base}/link") == "chat"
        assert required_scope("GET", "/api/conversations/c1/artifacts") == "chat"


class TestEmbedScope:
    async def test_embedded_session_sees_only_its_conversations(
        self, world: World, uploads: Path
    ) -> None:
        from fim_one.db.models import Agent
        from fim_one.db.models.embed import EmbedGrant, EmbedKey
        from fim_one.db.models.identity import IdentityProvider
        from fim_one.web.embed import create_embed_token

        owner = await world.user("owner")
        alice = await world.user("alice")
        org = await world.org("Acme", owner)
        await world.add(Agent(id="ag1", user_id=owner.id, name="a", instructions="x"))
        await world.add(Agent(id="ag2", user_id=owner.id, name="b", instructions="x"))
        provider = IdentityProvider(org_id=org.id, name="host", provider_type="embed")
        await world.add(provider)
        key = EmbedKey(
            org_id=org.id, name="k", key_prefix="femb_x", key_hash="h" * 64,
            agent_ids=["ag1"], allowed_origins=["https://h.test"], provider_id=provider.id,
        )
        await world.add(key)
        grant = EmbedGrant(
            embed_key_id=key.id, user_id=alice.id, host_subject="h1",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        await world.add(grant)
        mine = await _conv(world, alice, "c-in", agent_id="ag1")
        outside = await _conv(world, alice, "c-out", agent_id="ag2")
        url_in = _store(uploads, mine, "a.html", b"in")
        url_out = _store(uploads, outside, "a.html", b"out")

        h = {"Authorization": f"Bearer {create_embed_token(grant, key)}"}
        r = await world.call("GET", url_in, headers=h)
        assert r.content == b"in"
        await world.call("GET", url_out, headers=h, expect=404)
        link = (await world.call("POST", f"{url_in}/link", headers=h)).json()["data"]
        assert (await world.call("GET", link["url"])).content == b"in"
        # The grant ends: the link stops working.
        async with world.factory() as db:
            row = await db.get(EmbedGrant, grant.id)
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()
        await world.call("GET", link["url"], expect=401)
