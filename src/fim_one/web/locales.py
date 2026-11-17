"""Which language's text to use when a locale has none of its own.

Traditional Chinese falls back to Simplified Chinese before English: a
reader of zh-TW reads zh far better than en. Mirrors ``fallbackChain`` in
``frontend/src/i18n/locales.ts``.
"""

from __future__ import annotations

from collections.abc import Collection

__all__ = ["fallback_chain", "pick_locale"]

_FALLBACKS: dict[str, tuple[str, ...]] = {"zh-TW": ("zh",)}


def fallback_chain(locale: str | None) -> list[str]:
    """*locale*, then what stands in for it, then English (no duplicates)."""
    chain = [locale] if locale else []
    chain += list(_FALLBACKS.get(locale or "", ()))
    chain.append("en")
    return list(dict.fromkeys(chain))


def pick_locale(locale: str | None, available: Collection[str]) -> str:
    """The first locale of :func:`fallback_chain` that has text in *available*."""
    for candidate in fallback_chain(locale):
        if candidate in available:
            return candidate
    return "en"
