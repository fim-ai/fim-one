"""``Content-Disposition`` of the workflow export for non-Latin names."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from fim_one.web.api import workflows


@pytest.mark.parametrize(
    ("name", "fallback"),
    [
        ("Weekly Report", "workflow-Weekly-Report.json"),
        ("周报 流程", "workflow--.json"),
        ("Отчёт", "workflow-.json"),
    ],
)
async def test_export_filename_header(
    monkeypatch: pytest.MonkeyPatch, name: str, fallback: str
) -> None:
    wf = SimpleNamespace(
        user_id="u1",
        name=name,
        icon=None,
        description=None,
        blueprint=None,
        input_schema=None,
        output_schema=None,
    )

    async def _get(*_args: object) -> SimpleNamespace:
        return wf

    monkeypatch.setattr(workflows, "_get_accessible_workflow", _get)

    response = await workflows.export_workflow("w1", SimpleNamespace(id="u1"), None)

    disposition = response.headers["content-disposition"]
    assert f'filename="{fallback}"' in disposition
    encoded = disposition.split("filename*=UTF-8''")[1]
    assert unquote(encoded) == f"workflow-{name.replace(' ', '-')}.json"
