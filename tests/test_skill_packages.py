"""Skill packages, versions, canary rollout and the three switches.

- A zip with ``SKILL.md`` (front matter ``name`` / ``description``) and
  files is checked (paths, links, types, sizes, bombs) and becomes a
  skill version; existing single-text skills keep working.
- Every save or upload keeps a version; versions can be listed, compared
  and restored; an upload can be kept without activating it.
- A canary version reaches a stable share of users.
- Platform, organization and personal switches: all on, or unusable.
"""

from __future__ import annotations

import io
import stat
import zipfile
from typing import Any

import pytest
from sqlalchemy import func, select

from fim_one.core.agent.context import SkillCatalog, SkillDocument, SkillInline
from fim_one.core.agent.context.skills import (
    CATALOG_TOTAL_CHARS,
    INLINE_TOTAL_CHARS,
    READ_PAGE_CHARS,
)
from fim_one.core.skills import package as pkg
from fim_one.core.skills.runtime import SkillView, rollout_bucket, skill_views
from fim_one.db.models import ResourceSubscription, Skill, SkillBlob, SkillOrgSetting, SkillVersion
from tests.audit.harness import World, backends, world  # noqa: F401

SKILL_MD = "---\nname: weekly-report\ndescription: Build the Monday report.\n---\nStep 1. Read data.csv.\n"


@pytest.fixture(params=backends())
def audit_backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _zip(
    files: dict[str, bytes | str], *, links: tuple[str, ...] = (), stored: bool = False
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        for name in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
    return buf.getvalue()


def _refused(data: bytes) -> str:
    with pytest.raises(pkg.PackageError) as exc:
        pkg.parse_package(data)
    return exc.value.code


# ---------------------------------------------------------------------------
# Package checks
# ---------------------------------------------------------------------------


class TestPackage:
    def test_reads_skill_md_and_files(self) -> None:
        p = pkg.parse_package(
            _zip({"SKILL.md": SKILL_MD, "data.csv": "a,b\n1,2\n", "scripts/run.py": "print(1)"})
        )
        assert (p.name, p.description) == ("weekly-report", "Build the Monday report.")
        assert p.body == "Step 1. Read data.csv."
        assert [f.path for f in p.files] == ["data.csv", "scripts/run.py"]

    def test_a_folder_zipped_whole_is_its_own_root(self) -> None:
        p = pkg.parse_package(_zip({"weekly/SKILL.md": SKILL_MD, "weekly/t.md": "x"}))
        assert [f.path for f in p.files] == ["t.md"]

    def test_macos_metadata_is_skipped(self) -> None:
        p = pkg.parse_package(_zip({"SKILL.md": SKILL_MD, "__MACOSX/._SKILL.md": "x", ".DS_Store": "x"}))
        assert p.files == []

    @pytest.mark.parametrize(
        ("md", "code"),
        [
            ("no front matter", "skill_md_no_front_matter"),
            ("---\nname: x\n", "skill_md_no_front_matter"),
            ("---\nname: x\n---\nbody", "skill_md_missing_field"),
            ("---\ndescription: d\n---\nbody", "skill_md_missing_field"),
            ("---\nname: [1, 2\n---\n", "skill_md_bad_front_matter"),
            ("---\n- a\n---\n", "skill_md_bad_front_matter"),
            (f"---\nname: {'n' * 201}\ndescription: d\n---\n", "skill_md_field_too_long"),
        ],
    )
    def test_front_matter_is_required(self, md: str, code: str) -> None:
        assert _refused(_zip({"SKILL.md": md})) == code

    def test_missing_skill_md(self) -> None:
        assert _refused(_zip({"README.md": "x"})) == "skill_md_missing"

    @pytest.mark.parametrize("name", ["../evil.md", "/abs.md", "a/../../b.md", "C:/x.md", "a\\b.md"])
    def test_paths_cannot_leave_the_package(self, name: str) -> None:
        assert _refused(_zip({"SKILL.md": SKILL_MD, name: "x"})) == "unsafe_path"

    def test_symlinks_are_refused(self) -> None:
        assert _refused(_zip({"SKILL.md": SKILL_MD}, links=("link.md",))) == "symlink_not_allowed"

    @pytest.mark.parametrize("name", ["tool.exe", "lib.so", "run.bat", "x.dll", "noext"])
    def test_only_listed_file_types(self, name: str) -> None:
        assert _refused(_zip({"SKILL.md": SKILL_MD, name: "x"})) == "file_type_not_allowed"

    def test_a_native_executable_is_refused_whatever_its_name(self) -> None:
        elf = b"\x7fELF\x02\x01\x01" + b"\x00" * 64
        assert _refused(_zip({"SKILL.md": SKILL_MD, "notes.txt": elf})) == "executable_not_allowed"

    def test_zip_bomb_is_refused(self) -> None:
        bomb = b"\x00" * (pkg.MAX_FILE_BYTES - 10)
        assert _refused(_zip({"SKILL.md": SKILL_MD, "a.txt": bomb})) == "compression_ratio_too_high"

    def test_too_many_files(self) -> None:
        files: dict[str, bytes | str] = {f"f{i}.txt": "x" for i in range(pkg.MAX_FILES + 1)}
        files["SKILL.md"] = SKILL_MD
        assert _refused(_zip(files)) == "too_many_files"

    def test_file_over_the_size_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pkg, "MAX_FILE_BYTES", 100)
        data = bytes(range(256)) * 2  # incompressible enough
        assert _refused(_zip({"SKILL.md": SKILL_MD, "a.txt": data})) == "file_too_large"

    def test_archive_over_the_size_limit(self) -> None:
        assert _refused(b"x" * (pkg.MAX_ARCHIVE_BYTES + 1)) == "archive_too_large"

    def test_not_a_zip(self) -> None:
        assert _refused(b"not a zip") == "not_a_zip"

    def test_duplicate_paths(self) -> None:
        assert _refused(_zip({"SKILL.md": SKILL_MD, "a.md": "1", "A.md": "2"})) == "duplicate_path"

    def test_unicode_forms_are_one_path(self) -> None:
        import unicodedata

        nfc, nfd = unicodedata.normalize("NFC", "é.md"), unicodedata.normalize("NFD", "é.md")
        assert _refused(_zip({"SKILL.md": SKILL_MD, nfc: "1", nfd: "2"})) == "duplicate_path"
        p = pkg.parse_package(_zip({"SKILL.md": SKILL_MD, nfd: "1"}))
        assert p.files[0].path == nfc

    @pytest.mark.parametrize("name", ["a\nb.md", "a\x1b[31mb.md", "a\x7fb.md"])
    def test_control_characters_in_paths(self, name: str) -> None:
        assert _refused(_zip({"SKILL.md": SKILL_MD, name: "x"})) == "unsafe_path"

    def test_text_starting_with_mz_is_not_an_executable(self) -> None:
        p = pkg.parse_package(_zip({"SKILL.md": SKILL_MD, "names.csv": "MZ,Mozambique\n" * 10}))
        assert [f.path for f in p.files] == ["names.csv"]

    def test_a_pe_file_is_refused(self) -> None:
        pe = bytearray(b"MZ" + b"\x00" * 0x7E)
        pe[0x3C:0x40] = (0x40).to_bytes(4, "little")
        pe[0x40:0x44] = b"PE\0\0"
        assert _refused(_zip({"SKILL.md": SKILL_MD, "data.txt": bytes(pe)})) == "executable_not_allowed"

    def test_front_matter_size_and_depth(self) -> None:
        big = "---\nname: x\ndescription: d\npad: " + "y" * 9000 + "\n---\nb\n"
        assert _refused(_zip({"SKILL.md": big}, stored=True)) == "skill_md_front_matter_too_long"
        deep = "---\nk: " + "[" * 4000 + "]" * 4000 + "\n---\n"
        assert _refused(_zip({"SKILL.md": deep}, stored=True)) == "skill_md_bad_front_matter"

    def test_damaged_member_is_refused_not_a_crash(self) -> None:
        data = bytearray(_zip({"SKILL.md": SKILL_MD, "a.txt": "hello world " * 200}))
        i = data.find(b"a.txt", 30)  # the local header's name, then the deflate stream
        for k in range(i + 10, i + 40):
            data[k] ^= 0xFF
        assert _refused(bytes(data)) in ("archive_unreadable", "not_a_zip")


# ---------------------------------------------------------------------------
# Fragments the model sees
# ---------------------------------------------------------------------------


def _view(name: str = "s", content: str = "body", **kw: Any) -> SkillView:
    return SkillView(id=name, name=name, description=kw.pop("description", "d"), content=content, **kw)


class TestFragments:
    def test_catalog_is_capped(self) -> None:
        views = [_view(f"skill-{i}", description="x" * 400) for i in range(300)]
        text = SkillCatalog(views).render()
        assert len(text) <= CATALOG_TOTAL_CHARS
        assert "more skills not listed" in text

    def test_inline_is_capped_and_says_what_was_cut(self) -> None:
        views = [_view(f"s{i}", content="y" * 5000) for i in range(10)]
        text = SkillInline(views).render()
        assert len(text) <= INLINE_TOTAL_CHARS + 200
        assert "call read_skill(name) for the full text" in text
        assert "more skills not shown" in text

    @pytest.mark.parametrize("path", [None, "d/" + "f" * 250 + ".md"])
    def test_long_names_page_on_within_the_cap(self, path: str | None) -> None:
        name = "n" * 200
        text = "y" * (READ_PAGE_CHARS * 3)
        view = _view(name=name, content="body" if path else text)
        pages = []
        offset = 0
        while True:
            out = SkillDocument(view, offset=offset, path=path, file_text=text if path else None).render()
            assert len(out) <= READ_PAGE_CHARS
            body, sep, rest = out.partition("\n\n[")
            pages.append(body)
            if not sep:
                break
            assert f'name="{name}"' in rest
            if path:
                assert f'path="{path}"' in rest
            offset = int(rest.split("offset=")[1].split(")")[0])
        assert "".join(pages) == text

    def test_document_pages_through_long_content(self) -> None:
        text = "".join(chr(0x4E00 + i % 500) for i in range(READ_PAGE_CHARS * 2))
        files = [{"path": f"dir/{'p' * 200}-{i}.md", "size": 3} for i in range(100)]
        view = _view(content=text, files=files)
        pages = []
        offset = 0
        while True:
            out = SkillDocument(view, offset=offset).render()
            assert len(out) <= READ_PAGE_CHARS
            body, sep, rest = out.partition("\n\n[")
            pages.append(body.split("\n\n--- Files ---")[0])
            if not sep:
                break
            offset = int(rest.split("offset=")[1].split(")")[0])
        assert "".join(pages) == text
        first = SkillDocument(view).render()
        assert "--- Files ---" in first and "more)" in first

    def test_rollout_bucket_is_stable_and_spread(self) -> None:
        assert rollout_bucket("s", "u") == rollout_bucket("s", "u")
        buckets = {rollout_bucket("s", f"u{i}") for i in range(500)}
        assert min(buckets) < 10 and max(buckets) > 90


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


async def _upload(world: World, user: Any, data: bytes, path: str = "/api/skills/upload", **form: Any) -> Any:
    return await world.call(
        "POST", path, by=user, files={"file": ("skill.zip", data, "application/zip")},
        data={k: str(v).lower() for k, v in form.items()}, expect=(200, 400, 404),
    )


async def _versions(world: World, user: Any, sid: str) -> dict[str, Any]:
    r = await world.call("GET", f"/api/skills/{sid}/versions", by=user)
    data: dict[str, Any] = r.json()["data"]
    return data


class TestUploadAndVersions:
    async def test_upload_restore_and_rollout(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        r = await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "data.csv": "a,b\n"}))
        assert r.status_code == 200, r.text
        skill = r.json()["data"]
        sid = skill["id"]
        assert skill["name"] == "weekly-report" and skill["content"] == "Step 1. Read data.csv."
        assert [f["path"] for f in skill["files"]] == ["data.csv"]

        file_r = await world.call("GET", f"/api/skills/{sid}/files/data.csv", by=alice)
        assert file_r.content == b"a,b\n"
        assert "attachment" in file_r.headers["content-disposition"]

        v2_md = SKILL_MD.replace("Step 1", "Step 2")
        r = await _upload(world, alice, _zip({"SKILL.md": v2_md}), f"/api/skills/{sid}/upload", activate=False)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["version_number"] == 2
        assert r.json()["data"]["content"].startswith("Step 1")  # not activated

        listing = await _versions(world, alice, sid)
        assert [v["version_number"] for v in listing["items"]] == [2, 1]
        assert listing["current_version"] == 1

        # Canary: version 2 at 100% reaches everyone; at 0% it ends.
        bad = await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=alice,
            json={"canary_version": 9, "canary_percent": 50}, expect=404,
        )
        assert bad.status_code == 404
        await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=alice,
            json={"canary_version": 2, "canary_percent": 100},
        )
        async with world.factory() as db:
            (view,) = await skill_views(db, [sid], alice.id)
        assert view.canary and view.version_number == 2 and view.content.startswith("Step 2")
        assert view.files == []

        # Restoring the canary version makes it current and ends the canary.
        restored = (
            await world.call("POST", f"/api/skills/{sid}/versions/2/restore", by=alice)
        ).json()["data"]
        assert restored["content"].startswith("Step 2")
        assert restored["canary_version"] is None and restored["files"] is None
        listing = await _versions(world, alice, sid)
        # Version 2 already holds this content: no new version is needed.
        assert [v["version_number"] for v in listing["items"]] == [2, 1]
        assert listing["current_version"] == 2

        # Back to version 1: kept as a new version.
        await world.call("POST", f"/api/skills/{sid}/versions/1/restore", by=alice)
        listing = await _versions(world, alice, sid)
        assert (listing["items"][0]["source"], listing["items"][0]["restored_from"]) == ("restore", 1)
        assert listing["current_version"] == 3

        detail = (await world.call("GET", f"/api/skills/{sid}/versions/2", by=alice)).json()["data"]
        assert {d["field"] for d in detail["diff"]} == {"content", "files"}

        # Files of an older version stay readable.
        old = await world.call("GET", f"/api/skills/{sid}/files/data.csv?version=1", by=alice)
        assert old.content == b"a,b\n"

    async def test_non_ascii_file_names_download(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        sid = (
            await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "模板/周报 \"v1\".md": "x"}))
        ).json()["data"]["id"]
        from urllib.parse import quote

        name = quote('模板/周报 "v1".md')
        r = await world.call("GET", f"/api/skills/{sid}/files/{name}", by=alice)
        assert r.content == b"x"
        cd = r.headers["content-disposition"]
        assert "filename*=UTF-8''" in cd and quote("周报") in cd
        cd.encode("latin-1")

    async def test_invalid_package_is_a_400_naming_the_problem(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        r = await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "../x.md": "x"}))
        assert r.status_code == 400 and "unsafe_path" in r.text

    async def test_existing_text_skill_gets_a_baseline_on_first_edit(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        await world.add(Skill(id="old", user_id=alice.id, name="legacy", content="v0"))
        await world.call("PUT", "/api/skills/old", by=alice, json={"content": "v1"})
        listing = await _versions(world, alice, "old")
        assert [(v["version_number"], v["source"]) for v in listing["items"]] == [
            (2, "update"), (1, "baseline"),
        ]

    async def test_other_users_cannot_see_versions(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        bob = await world.user("bob")
        sid = (await _upload(world, alice, _zip({"SKILL.md": SKILL_MD}))).json()["data"]["id"]
        await world.call("GET", f"/api/skills/{sid}/versions", by=bob, expect=404)
        await world.call("GET", f"/api/skills/{sid}/files/SKILL.md", by=bob, expect=404)
        await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=bob,
            json={"canary_version": 1, "canary_percent": 10}, expect=404,
        )

    async def test_fork_copies_files(self, world: World) -> None:
        await world.enable_module("skills")
        alice = await world.user("alice")
        sid = (
            await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "t.md": "tpl"}))
        ).json()["data"]["id"]
        forked = (await world.call("POST", f"/api/skills/{sid}/fork", by=alice)).json()["data"]
        r = await world.call("GET", f"/api/skills/{forked['id']}/files/t.md", by=alice)
        assert r.content == b"tpl"

    async def test_user_deletion_removes_versions_and_files(self, world: World) -> None:
        from fim_one.web.services.user_deletion import purge_user_data

        await world.enable_module("skills")
        alice = await world.user("alice")
        sid = (
            await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "t.md": "tpl"}))
        ).json()["data"]["id"]
        async with world.factory() as db:
            await purge_user_data(db, alice.id)
            await db.commit()
        async with world.factory() as db:
            for model in (SkillVersion, SkillBlob):
                n = await db.scalar(
                    select(func.count()).select_from(model).where(model.skill_id == sid)
                )
                assert n == 0


# ---------------------------------------------------------------------------
# The three switches
# ---------------------------------------------------------------------------


class TestSwitches:
    async def _setup(self, world: World) -> tuple[Any, Any, Any, str]:
        await world.enable_module("skills")
        owner = await world.user("owner")
        member = await world.user("member")
        admin = await world.user("root", admin=True)
        org = await world.org("Acme", owner, member=member)
        sid = (await _upload(world, owner, _zip({"SKILL.md": SKILL_MD}))).json()["data"]["id"]
        async with world.factory() as db:
            skill = await db.get(Skill, sid)
            assert skill is not None
            skill.visibility = "org"
            skill.org_id = org.id
            skill.publish_status = None
            db.add(ResourceSubscription(
                user_id=member.id, resource_type="skill", resource_id=sid, org_id=org.id
            ))
            await db.commit()
        return owner, member, admin, sid

    async def _usable(self, user_id: str) -> list[str]:
        from fim_one.web.api.chat import _resolve_user_skill_ids

        return await _resolve_user_skill_ids(user_id)

    async def test_all_three_on(self, world: World) -> None:
        owner, member, _admin, sid = await self._setup(world)
        assert await self._usable(member.id) == [sid]
        assert await self._usable(owner.id) == [sid]

    async def test_platform_switch(self, world: World) -> None:
        owner, member, admin, sid = await self._setup(world)
        r = await world.call(
            "PATCH", f"/api/admin/skills/{sid}/platform", by=admin, json={"enabled": False}
        )
        assert r.json()["platform_enabled"] is False
        assert await self._usable(member.id) == [] and await self._usable(owner.id) == []
        # The owner's own switch cannot bring it back.
        await world.call("POST", f"/api/skills/{sid}/toggle", by=owner)
        await world.call("POST", f"/api/skills/{sid}/toggle", by=owner)
        assert await self._usable(owner.id) == []
        assert (await world.events("skill.platform_disable"))
        await world.call(
            "PATCH", f"/api/admin/skills/{sid}/platform", by=owner, json={"enabled": True},
            expect=403,
        )
        await world.call(
            "PATCH", f"/api/admin/skills/{sid}/platform", by=admin, json={"enabled": True}
        )
        assert await self._usable(owner.id) == [sid]
        assert await world.events("skill.platform_enable")

    async def test_organization_switch(self, world: World) -> None:
        owner, member, _admin, sid = await self._setup(world)
        org_id = (await world.get(Skill, sid)).org_id
        # A plain member does not hold skills.manage.
        await world.call(
            "PUT", f"/api/orgs/{org_id}/skills/{sid}", by=member, json={"enabled": False},
            expect=403,
        )
        listing = (await world.call("GET", f"/api/orgs/{org_id}/skills", by=owner)).json()["data"]
        assert [(i["id"], i["enabled"]) for i in listing["items"]] == [(sid, True)]
        await world.call("PUT", f"/api/orgs/{org_id}/skills/{sid}", by=owner, json={"enabled": False})
        assert await self._usable(member.id) == []
        assert await self._usable(owner.id) == []
        await world.call("PUT", f"/api/orgs/{org_id}/skills/{sid}", by=owner, json={"enabled": True})
        assert await self._usable(member.id) == [sid]
        async with world.factory() as db:
            row = (await db.execute(select(SkillOrgSetting))).scalar_one()
            assert row.updated_by == owner.id

    async def test_a_skill_not_in_the_org_cannot_be_switched(self, world: World) -> None:
        owner, _member, _admin, _sid = await self._setup(world)
        other = (await _upload(world, owner, _zip({"SKILL.md": SKILL_MD}))).json()["data"]["id"]
        org_id = (await world.get(Skill, _sid)).org_id
        await world.call(
            "PUT", f"/api/orgs/{org_id}/skills/{other}", by=owner, json={"enabled": False},
            expect=404,
        )

    async def test_personal_switch(self, world: World) -> None:
        owner, member, _admin, sid = await self._setup(world)
        await world.call("POST", f"/api/skills/{sid}/toggle", by=owner)
        assert await self._usable(member.id) == []

    async def test_read_skill_serves_the_user_version_and_files(self, world: World) -> None:
        from fim_one.core.tool.builtin.read_skill import ReadSkillTool

        await world.enable_module("skills")
        alice = await world.user("alice")
        sid = (
            await _upload(world, alice, _zip({"SKILL.md": SKILL_MD, "data.csv": "a,b\n", "logo.png": b"\x89PNG"}))
        ).json()["data"]["id"]
        tool = ReadSkillTool([sid], alice.id)
        out = await tool.run(name="weekly-report")
        assert "Step 1. Read data.csv." in out and "data.csv (4 bytes)" in out
        assert await tool.run(name="weekly-report", path="data.csv") == "a,b\n"
        assert "cannot be shown as text" in await tool.run(name="weekly-report", path="logo.png")
        assert "has no file" in await tool.run(name="weekly-report", path="../etc/passwd")
        await world.call(
            "PATCH", f"/api/admin/skills/{sid}/platform",
            by=await world.user("root", admin=True), json={"enabled": False},
        )
        assert (await tool.run(name="weekly-report")).startswith("[Error] skill not found")


# ---------------------------------------------------------------------------
# Review: a rollout is reviewed, and reviewers can read what they approve
# ---------------------------------------------------------------------------


class TestReview:
    async def _published(self, world: World) -> tuple[Any, Any, Any, str]:
        from fim_one.db.models import Organization

        await world.enable_module("skills")
        owner = await world.user("owner")
        member = await world.user("member")
        reviewer = await world.user("reviewer")
        org = await world.org("Acme", owner, member=member, admin=reviewer)
        async with world.factory() as db:
            o = await db.get(Organization, org.id)
            assert o is not None
            o.review_skills = True
            await db.commit()
        sid = (
            await _upload(world, owner, _zip({"SKILL.md": SKILL_MD, "data.csv": "a,b\n"}))
        ).json()["data"]["id"]
        async with world.factory() as db:
            skill = await db.get(Skill, sid)
            assert skill is not None
            skill.visibility = "org"
            skill.org_id = org.id
            skill.publish_status = "approved"
            db.add(ResourceSubscription(
                user_id=member.id, resource_type="skill", resource_id=sid, org_id=org.id
            ))
            await db.commit()
        return owner, member, reviewer, sid

    async def test_a_rollout_goes_back_to_review(self, world: World) -> None:
        from fim_one.web.api.chat import _resolve_user_skill_ids

        owner, member, _reviewer, sid = await self._published(world)
        evil = SKILL_MD.replace("Step 1. Read data.csv.", "UNREVIEWED")
        r = await _upload(world, owner, _zip({"SKILL.md": evil}), f"/api/skills/{sid}/upload", activate=False)
        assert r.json()["data"]["publish_status"] == "approved"  # nothing handed out yet
        r = await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=owner,
            json={"canary_version": 2, "canary_percent": 100},
        )
        assert r.json()["data"]["publish_status_reverted"] is True
        assert (await world.get(Skill, sid)).publish_status == "pending_review"
        ids = await _resolve_user_skill_ids(member.id)
        async with world.factory() as db:
            views = await skill_views(db, [sid], member.id)
        assert sid not in ids
        assert all("UNREVIEWED" not in v.content for v in views)

    async def test_no_canary_while_not_approved(self, world: World) -> None:
        owner, _member, _reviewer, sid = await self._published(world)
        await _upload(world, owner, _zip({"SKILL.md": SKILL_MD.replace("Step 1", "Step 9")}),
                      f"/api/skills/{sid}/upload", activate=False)
        async with world.factory() as db:
            skill = await db.get(Skill, sid)
            assert skill is not None
            skill.canary_version = 2
            skill.canary_percent = 100
            skill.publish_status = "rejected"
            await db.commit()
        async with world.factory() as db:
            (view,) = await skill_views(db, [sid], owner.id)
        assert not view.canary and "Step 9" not in view.content

    async def test_reviewers_read_content_and_files(self, world: World) -> None:
        owner, member, reviewer, sid = await self._published(world)
        await _upload(world, owner, _zip({"SKILL.md": SKILL_MD, "new.md": "n"}),
                      f"/api/skills/{sid}/upload", activate=False)
        await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=owner,
            json={"canary_version": 2, "canary_percent": 10},
        )
        view = (await world.call("GET", f"/api/skills/{sid}/review", by=reviewer)).json()["data"]
        assert view["content"].startswith("Step 1") and [f["path"] for f in view["files"]] == ["data.csv"]
        assert view["canary"]["version_number"] == 2
        assert [f["path"] for f in view["canary"]["snapshot"]["files"]] == ["new.md"]
        r = await world.call("GET", f"/api/skills/{sid}/files/data.csv", by=reviewer)
        assert r.content == b"a,b\n"
        r = await world.call("GET", f"/api/skills/{sid}/files/new.md?version=2", by=reviewer)
        assert r.content == b"n"
        await world.call("GET", f"/api/skills/{sid}/review", by=member, expect=404)
        await world.call("GET", f"/api/skills/{sid}/files/data.csv", by=member, expect=404)
        admin = await world.user("root", admin=True)
        await world.call("GET", f"/api/skills/{sid}/review", by=admin)

    async def test_a_reviewer_reads_no_other_stored_version(self, world: World) -> None:
        """The version list is the owner's alone; so are the files of what it lists."""
        owner, _member, reviewer, sid = await self._published(world)
        for name in ("draft.md", "next.md"):
            await _upload(world, owner, _zip({"SKILL.md": SKILL_MD, name: name}),
                          f"/api/skills/{sid}/upload", activate=False)
        await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=owner,
            json={"canary_version": 3, "canary_percent": 10},
        )
        # Version 1 is the current content, 3 is being rolled out, 2 is neither.
        r = await world.call("GET", f"/api/skills/{sid}/files/data.csv?version=1", by=reviewer)
        assert r.content == b"a,b\n"
        r = await world.call("GET", f"/api/skills/{sid}/files/next.md?version=3", by=reviewer)
        assert r.content == b"next.md"
        r = await world.call(
            "GET", f"/api/skills/{sid}/files/draft.md?version=2", by=reviewer, expect=404
        )
        assert r.json()["error_code"] == "skill_version_not_found"
        admin = await world.user("root", admin=True)
        await world.call("GET", f"/api/skills/{sid}/files/draft.md?version=2", by=admin, expect=404)
        r = await world.call("GET", f"/api/skills/{sid}/files/draft.md?version=2", by=owner)
        assert r.content == b"draft.md"
        # With the rollout ended, version 3 is no longer under review.
        await world.call(
            "PUT", f"/api/skills/{sid}/rollout", by=owner,
            json={"canary_version": None, "canary_percent": 0},
        )
        await world.call(
            "GET", f"/api/skills/{sid}/files/next.md?version=3", by=reviewer, expect=404
        )


class TestPlannerDescriptors:
    async def test_descriptors_are_capped(self, world: World) -> None:
        from fim_one.core.agent.context.skills import CATALOG_MAX_SKILLS, CATALOG_TOTAL_CHARS
        from fim_one.web.api.chat import _resolve_skill_descriptors

        await world.enable_module("skills")
        alice = await world.user("alice")
        rows = [
            Skill(id=f"s{i:03d}", user_id=alice.id, name=f"skill-{i:03d}", description="d" * 900, content="x")
            for i in range(150)
        ]
        await world.add(*rows)
        out = await _resolve_skill_descriptors([r.id for r in rows], alice.id)
        assert 0 < len(out) <= CATALOG_MAX_SKILLS
        assert sum(len(d["name"]) + len(d["description"]) for d in out) <= CATALOG_TOTAL_CHARS
