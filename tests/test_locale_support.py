"""Traditional Chinese (zh-TW) is a supported UI locale end to end.

Every request schema that carries a locale must accept it — a schema left
behind answers 400 and the preference silently fails to save.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import String

from fim_one.core.utils import get_language_directive
from fim_one.db.models import User
from fim_one.web.schemas import auth as auth_schemas
from fim_one.web.schemas.auth import (
    SUPPORTED_LOCALES,
    SendForgotCodeRequest,
    SendLoginCodeRequest,
    SendResetCodeRequest,
    SendVerificationCodeRequest,
    UpdateProfileRequest,
)
from tests.audit.harness import World, world  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent

_LOCALE_SCHEMAS: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (SendVerificationCodeRequest, {"email": "a@example.test"}),
    (SendLoginCodeRequest, {"email": "a@example.test"}),
    (SendResetCodeRequest, {}),
    (SendForgotCodeRequest, {"email": "a@example.test"}),
]

BAD_VALUES = ["zh-tw", "zh_TW", "zh-Hant", "zh-CN", "xx", "", "zh-TW ", "en|zh"]


def _locale_field_schemas() -> list[type[BaseModel]]:
    """Every model in the module with a ``locale`` field."""
    return [
        obj
        for obj in vars(auth_schemas).values()
        if isinstance(obj, type)
        and issubclass(obj, BaseModel)
        and obj is not BaseModel
        and "locale" in obj.model_fields
    ]


class TestLocaleSchemas:
    def test_every_locale_schema_is_covered(self) -> None:
        assert {m for m, _ in _LOCALE_SCHEMAS} == set(_locale_field_schemas())

    @pytest.mark.parametrize(("model", "base"), _LOCALE_SCHEMAS)
    @pytest.mark.parametrize("locale", SUPPORTED_LOCALES)
    def test_accepts_every_supported_locale(
        self, model: type[BaseModel], base: dict[str, Any], locale: str
    ) -> None:
        assert getattr(model(**base, locale=locale), "locale") == locale  # noqa: B009

    @pytest.mark.parametrize(("model", "base"), _LOCALE_SCHEMAS)
    @pytest.mark.parametrize("value", BAD_VALUES)
    def test_rejects_other_values(
        self, model: type[BaseModel], base: dict[str, Any], value: str
    ) -> None:
        with pytest.raises(ValidationError):
            model(**base, locale=value)

    def test_zh_tw_is_supported(self) -> None:
        assert "zh-TW" in SUPPORTED_LOCALES


class TestPreferredLanguage:
    @pytest.mark.parametrize("value", ["auto", *SUPPORTED_LOCALES])
    def test_accepts(self, value: str) -> None:
        parsed = UpdateProfileRequest.model_validate({"preferred_language": value})
        assert parsed.preferred_language == value

    @pytest.mark.parametrize("value", BAD_VALUES)
    def test_rejects(self, value: str) -> None:
        with pytest.raises(ValidationError):
            UpdateProfileRequest.model_validate({"preferred_language": value})

    def test_fits_the_column(self) -> None:
        column_type = User.__table__.c.preferred_language.type
        assert isinstance(column_type, String) and column_type.length is not None
        assert all(len(v) <= column_type.length for v in SUPPORTED_LOCALES)


class TestFrontendInStep:
    def test_frontend_supported_locales_match(self) -> None:
        source = (ROOT / "frontend" / "src" / "i18n" / "locales.ts").read_text(encoding="utf-8")
        m = re.search(r"SUPPORTED_LOCALES = \[([^\]]*)\]", source)
        assert m is not None
        frontend = tuple(re.findall(r'"([^"]+)"', m.group(1)))
        assert frontend == SUPPORTED_LOCALES


class TestTranslateScript:
    @pytest.fixture(scope="class")
    def translate(self) -> Any:
        spec = importlib.util.spec_from_file_location(
            "translate_script_locales", ROOT / "scripts" / "translate.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_every_non_english_locale_is_a_target(self, translate: Any) -> None:
        assert set(translate.TARGET_LOCALES) == set(SUPPORTED_LOCALES) - {"en"}
        assert "zh-TW" in translate.discover_locales()

    def test_zh_tw_is_named_in_prompts(self, translate: Any) -> None:
        assert "Traditional Chinese" in translate.prompt_locale("zh-TW")
        assert translate.prompt_locale("zh") == "zh"

    def test_zh_tw_gets_the_cjk_checks(self, translate: Any) -> None:
        assert translate._check_untranslated("Knowledge base settings", "zh-TW") is True
        assert translate._check_untranslated("知識庫設定", "zh-TW") is False

    def test_zh_tw_is_ui_only(self, translate: Any) -> None:
        assert "zh-TW" in translate.UI_ONLY_LOCALES

    def test_changelog_headings_cover_every_target(self, translate: Any) -> None:
        for terms in translate._CHANGELOG_SECTIONS.values():
            assert set(translate.TARGET_LOCALES) <= set(terms)


class TestLanguageDirective:
    def test_zh_tw_asks_for_traditional_chinese(self) -> None:
        directive = get_language_directive("zh-TW")
        assert directive is not None and "繁體中文" in directive

    def test_auto_has_none(self) -> None:
        assert get_language_directive("auto") is None


async def test_preference_saves_and_comes_back(world: World) -> None:  # noqa: F811
    ann = await world.user("ann")

    await world.call("PATCH", "/api/auth/profile", by=ann, json={"preferred_language": "zh-TW"})
    me = (await world.call("GET", "/api/auth/me", by=ann)).json()
    assert me.get("data", me)["preferred_language"] == "zh-TW"
    assert (await world.get(User, ann.id)).preferred_language == "zh-TW"

    await world.call(
        "PATCH", "/api/auth/profile", by=ann, json={"preferred_language": "zh-tw"}, expect=422
    )
    assert (await world.get(User, ann.id)).preferred_language == "zh-TW"


async def test_verification_email_receives_zh_tw(world: World) -> None:  # noqa: F811
    sender = AsyncMock()
    with (
        patch("fim_one.web.api.auth._smtp_configured", return_value=True),
        patch("fim_one.web.api.auth.send_verification_email", sender),
    ):
        await world.call(
            "POST",
            "/api/auth/send-verification-code",
            json={"email": "new@example.test", "locale": "zh-TW"},
        )
    assert sender.await_args is not None
    assert sender.await_args.kwargs["locale"] == "zh-TW"


class TestTraditionalChineseFallsBackToSimplified:
    def test_the_chain(self) -> None:
        from fim_one.web.locales import fallback_chain, pick_locale

        assert fallback_chain("zh-TW") == ["zh-TW", "zh", "en"]
        assert fallback_chain("ja") == ["ja", "en"]
        assert fallback_chain(None) == ["en"]
        assert pick_locale("zh-TW", {"en", "zh"}) == "zh"
        assert pick_locale("zh-TW", {"en", "zh", "zh-TW"}) == "zh-TW"
        assert pick_locale("ko", {"en", "zh"}) == "en"

    @pytest.mark.parametrize(
        ("locale", "simplified"), [("zh-TW", True), ("zh", True), ("ja", False)]
    )
    async def test_verification_email(self, locale: str, simplified: bool) -> None:
        from fim_one.web import email

        sent: list[tuple[str, str, str]] = []
        with patch.object(email, "_send_email", lambda *a: sent.append(a)):
            await email.send_verification_email("a@example.test", "123456", locale=locale)
        ((_, subject, _),) = sent
        assert ("验证码" in subject) is simplified

    def test_conversation_export_labels(self) -> None:
        from fim_one.web.api.export import _t

        assert _t("untitled", "zh-TW") == _t("untitled", "zh") != _t("untitled", "en")
        assert _t("untitled", "ja") == _t("untitled", "en")
