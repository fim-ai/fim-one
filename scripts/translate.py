#!/usr/bin/env python3
"""Incremental translation script for FIM One i18n JSON, docs MDX, and README files.

Uses the project's Fast LLM via LiteLLM (supports OpenAI, Anthropic, and any
OpenAI-compatible relay). Provider is auto-detected from the base URL.

Usage:
    uv run scripts/translate.py                     # translate only git-staged EN files
    uv run scripts/translate.py --all               # retranslate everything (ignore cache)
    uv run scripts/translate.py --files a b c       # specific files
    uv run scripts/translate.py --locale zh ja      # override target locales
    uv run scripts/translate.py --all --locale zh-TW  # backfill a newly added locale
    uv run scripts/translate.py --concurrency 10    # max parallel API calls (default: 3)
    uv run scripts/translate.py --repair-leaks      # strip leaked translator instructions (no LLM)

Environment (read from .env + os.environ):
    FAST_LLM_API_KEY   → fallback LLM_API_KEY
    FAST_LLM_BASE_URL  → fallback LLM_BASE_URL  → default https://api.openai.com/v1
    FAST_LLM_MODEL     → fallback LLM_MODEL      → default gpt-4o-mini

Git hook mode (GIT_HOOK=1): after translating, runs `git add` on all output
files plus the committed .translation-hashes.json index.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import litellm

# Align with project's LiteLLM config
litellm.num_retries = 0  # We handle retries ourselves
litellm.drop_params = True
litellm.suppress_debug_info = True


# ---------------------------------------------------------------------------
# Project root
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Thread-safe print
# ---------------------------------------------------------------------------

_print_lock = threading.Lock()
# Global semaphore limiting concurrent API calls (not file workers).
# Prevents overwhelming API proxies. Set via --concurrency flag.
_api_semaphore: threading.Semaphore | None = None


def tprint(*args: Any, **kwargs: Any) -> None:
    with _print_lock:
        print(*args, **kwargs, flush=True)


# ---------------------------------------------------------------------------
# Committed EN-section hash index (.translation-hashes.json, KB-sized).
# Stores ONLY hashes of EN sources — never translations. Used to decide which
# already-committed translated sections can be reused verbatim.
#   MDX/README cache_key (e.g. "docs/foo.mdx", "README.md") -> {locale: [en_section_hash, ...]}
#   JSON cache_key       ("json_hashes/foo.json")          -> {locale: {key: en_value_hash}}
# ---------------------------------------------------------------------------

_HASHES_PATH = ROOT / ".translation-hashes.json"
_hashes: dict[str, Any] | None = None
_hashes_lock = threading.Lock()


def _get_hashes() -> dict[str, Any]:
    global _hashes
    if _hashes is None:
        try:
            _hashes = json.loads(_HASHES_PATH.read_text(encoding="utf-8")) if _HASHES_PATH.exists() else {}
        except Exception:
            _hashes = {}
    return _hashes


def _flush_hashes() -> None:
    with _hashes_lock:
        if _hashes is not None:
            _HASHES_PATH.write_text(
                json.dumps(_hashes, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )


def _hashes_get_sections(cache_key: str, locale: str) -> list[str] | None:
    with _hashes_lock:
        v = _get_hashes().get(cache_key, {}).get(locale)
        return list(v) if isinstance(v, list) else None


def _hashes_put_sections(cache_key: str, locale: str, section_hashes: list[str]) -> None:
    with _hashes_lock:
        _get_hashes().setdefault(cache_key, {})[locale] = section_hashes


def _hashes_get_json(cache_key: str, locale: str) -> dict[str, str]:
    with _hashes_lock:
        return dict(_get_hashes().get(cache_key, {}).get(locale, {}))


def _hashes_put_json(cache_key: str, locale: str, updates: dict[str, str]) -> None:
    with _hashes_lock:
        _get_hashes().setdefault(cache_key, {}).setdefault(locale, {}).update(updates)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _split_sections(content: str) -> list[str]:
    """Split markdown/MDX into sections at each heading line.

    Code-fence-aware: lines starting with '#' inside fenced code blocks
    (``` ... ```) are NOT treated as section boundaries. This prevents
    bash comments like '# Configure' from fragmenting code blocks and
    causing the LLM to mangle their structure.
    """
    sections: list[str] = []
    current: list[str] = []
    in_code_fence = False
    for line in content.splitlines(keepends=True):
        stripped = line.rstrip("\n\r")
        # Track code fence state (``` or ~~~, with optional language tag)
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code_fence = not in_code_fence
        if not in_code_fence and line.startswith("#") and current:
            sections.append("".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append("".join(current))
    return sections


def _placeholder_token(kind: str, index: int) -> str:
    """Return an MDX-safe shield token.

    HTML comments (`<!-- ... -->`) cannot be used: Mintlify's MDX parser
    rejects them (`Unexpected character '!' before name`). `@@KIND_N@@`
    survives MDX and is unlikely to appear in source prose.
    """
    return f"@@{kind}_{index}@@"


def _shield_code_blocks(text: str) -> tuple[str, list[str]]:
    """Extract fenced code blocks, replacing with @@CODE_BLOCK_N@@ placeholders.

    This prevents the LLM from translating or breaking code block content
    (e.g. turning bash comments like '# Configure' into markdown headings).
    """
    blocks: list[str] = []
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    in_block = False
    block_lines: list[str] = []
    fence_char = ""

    for line in lines:
        stripped = line.strip()
        if not in_block:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_block = True
                fence_char = stripped[0]
                block_lines = [line]
            else:
                result.append(line)
        else:
            block_lines.append(line)
            # Closing fence: same char, at least 3, no other content
            if stripped.startswith(fence_char * 3) and stripped.rstrip(fence_char) == "":
                blocks.append("".join(block_lines))
                result.append(f"{_placeholder_token('CODE_BLOCK', len(blocks) - 1)}\n")
                in_block = False
                block_lines = []

    # Handle unclosed code block (shouldn't happen but be safe)
    if block_lines:
        blocks.append("".join(block_lines))
        result.append(f"{_placeholder_token('CODE_BLOCK', len(blocks) - 1)}\n")

    return "".join(result), blocks


#: Matches a shielded placeholder in either family, tolerating the whitespace
#: the LLM likes to add inside the token (``@@ JSX_3 @@``). Also accepts the
#: legacy HTML-comment form so a mixed restore still works during repair.
_PLACEHOLDER_RE = re.compile(
    r"(?:@@\s*(JSX|CODE_BLOCK)_(\d+)\s*@@|<!--\s*(JSX|CODE_BLOCK)_(\d+)\s*-->)"
)


def _placeholder_match_kind_index(match: re.Match[str]) -> tuple[str, int]:
    kind = match.group(1) or match.group(3)
    index = match.group(2) or match.group(4)
    if kind is None or index is None:
        raise ValueError(f"malformed placeholder match: {match.group(0)!r}")
    return kind, int(index)


def _check_placeholders(text: str, kind: str, expected: int) -> str | None:
    """Verify the model returned every shielded placeholder once, in order.

    Must run on the RAW model output, before any restore: once restore has
    run the evidence is gone.

    Shielding numbers placeholders in document order, so a faithful
    translation carries ``0..expected-1`` exactly once and still ascending.
    Any other shape means the model dropped, invented, duplicated, or MOVED
    a placeholder.

    Reordering is the dangerous one and the reason this check exists at all.
    Restore is positional — it swaps ``@@JSX_6@@`` for ``comments[6]``
    wherever that token now sits. If the model moved the token to another
    line, restore cheerfully lands the right content in the wrong place: a
    dev/ pointer ends up on a bullet it does not belong to. That output is
    still valid MDX, so nothing downstream catches it. Only a dropped or
    invented token leaves a bare placeholder for later validation to trip
    over, which is why the silent half of this bug survived so long.

    ``expected == 0`` is not a no-op: an invented token in a section that
    had none is still a leak, and the old HTML-comment form of that leak
    is what broke Mintlify.

    Returns None when sound, else a human-readable reason.
    """
    found = [
        idx
        for m in _PLACEHOLDER_RE.finditer(text)
        for found_kind, idx in [_placeholder_match_kind_index(m)]
        if found_kind == kind
    ]
    if expected == 0:
        if not found:
            return None
        invented = sorted(set(found))
        return f"{kind} invented {invented}"
    if found == list(range(expected)):
        return None

    reasons: list[str] = []
    missing = sorted(set(range(expected)) - set(found))
    invented = sorted({n for n in found if n >= expected})
    duped = sorted({n for n in found if found.count(n) > 1})
    if missing:
        reasons.append(f"{kind} dropped {missing}")
    if invented:
        reasons.append(f"{kind} invented {invented}")
    if duped:
        reasons.append(f"{kind} duplicated {duped}")
    if not reasons:
        # Same multiset, different order — the silent-corruption case.
        reasons.append(f"{kind} reordered ({found} != {list(range(expected))})")
    return "; ".join(reasons)


def _restore_code_blocks(text: str, blocks: list[str]) -> str:
    """Re-insert original code blocks from placeholders."""

    def _sub(match: re.Match[str]) -> str:
        found_kind, idx = _placeholder_match_kind_index(match)
        if found_kind != "CODE_BLOCK":
            return match.group(0)
        if idx >= len(blocks):
            return match.group(0)
        return blocks[idx].rstrip("\n")

    return _PLACEHOLDER_RE.sub(_sub, text)


_JSX_COMMENT_RE = re.compile(r"\{/\*.*?\*/\}", flags=re.DOTALL)


def _shield_jsx_comments(text: str) -> tuple[str, list[str]]:
    """Extract `{/* ... */}` JSX comments, replacing with @@JSX_N@@ placeholders.

    JSX comments are used in MDX files (e.g. `docs/roadmap.mdx`) as invisible
    pointers to internal `dev/` companion files. Mintlify strips them at compile
    time so end-users never see them, but Claude reading the file source picks
    them up to find related design docs. Translation must preserve them
    verbatim — otherwise the LLM treats them as natural-language text and
    happily translates the path / hint into other languages, breaking the
    invisible-pointer contract.
    """
    comments: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        comments.append(match.group(0))
        return _placeholder_token("JSX", len(comments) - 1)

    shielded = _JSX_COMMENT_RE.sub(_sub, text)
    return shielded, comments


def _restore_jsx_comments(text: str, comments: list[str]) -> str:
    """Re-insert original JSX comments from placeholders.

    Restores by the index carried in the token, wherever it sits. Pair with
    :func:`_check_placeholders` on the raw model output — this function
    cannot tell a correctly-placed token from a moved one.
    """

    def _sub(match: re.Match[str]) -> str:
        found_kind, idx = _placeholder_match_kind_index(match)
        if found_kind != "JSX":
            return match.group(0)
        if idx >= len(comments):
            return match.group(0)
        return comments[idx]

    return _PLACEHOLDER_RE.sub(_sub, text)


#: Generic prompt names the model sometimes copies into the translation.
#: Numeric shield tokens are restored separately; the literal ``_N`` form
#: is never a real placeholder and is the leak that broke Mintlify.
_GENERIC_SHIELD_RE = re.compile(
    r"(?:<!--\s*)?(?:JSX|CODE_BLOCK)_N(?:\s*-->)?"
    r"|@@\s*(?:JSX|CODE_BLOCK)_N\s*@@"
)

#: Instruction sentences the translator prepends for the model. A faithful
#: translation never contains these English (or echoed) prompt fragments.
_INSTRUCTION_LEAK_RE = re.compile(
    r"(?i)(?:"
    r"placeholders? represent pre-extracted|"
    r"pre-extracted (?:code blocks|JSX comments)|"
    r"Preserve each placeholder exactly as-is|"
    r"Do NOT translate, modify, or remove them|"
    r"Never emit HTML comments"
    r")"
)

def _source_allows_html_comments(src_path: Path, en_text: str) -> bool:
    """README keeps source HTML comments; MDX may keep them only in prose from EN.

    A source ``<!--`` inside fenced or inline code must not license a raw
    comment in the translated prose. Mintlify still rejects that.
    """
    if src_path.name.startswith("README"):
        return True
    return "<!--" in _mdx_prose(en_text)


def _translator_artifact_issue(text: str, *, allow_html_comments: bool) -> str | None:
    """Return a reason if translator internals leaked into model output.

    MDX rejects HTML comments in prose. Comments that appear only inside
    fenced or inline code are kept. README files keep the All-Contributors
    HTML comments from the English source, so ``allow_html_comments`` is
    true there — the instruction leak is still rejected.
    """
    if _GENERIC_SHIELD_RE.search(text):
        return "generic shield token leaked (CODE_BLOCK_N / JSX_N)"
    if _INSTRUCTION_LEAK_RE.search(text):
        return "translator instruction text leaked into output"
    if _PLACEHOLDER_RE.search(text):
        return "unrestored shield placeholder leaked into output"
    if not allow_html_comments and "<!--" in _mdx_prose(text):
        return "HTML comment leaked into MDX"
    return None


def _line_is_translator_leak(line: str, *, mdx: bool) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _GENERIC_SHIELD_RE.search(stripped) or _INSTRUCTION_LEAK_RE.search(stripped):
        return True
    if mdx and "<!--" in _strip_inline_code(stripped):
        return True
    return False


def _leading_indent(line: str) -> int:
    """Count leading spaces; a tab counts as four columns."""
    indent = 0
    for ch in line:
        if ch == " ":
            indent += 1
        elif ch == "\t":
            indent += 4
        else:
            break
    return indent


def _opening_fence(line: str) -> tuple[str, int, int] | None:
    """Return ``(fence_char, length, indent)`` when ``line`` opens a fence.

    Docs indent fences inside ``<Step>`` and ``<Accordion>``, so an opener
    may start after four or more spaces. ``_shield_code_blocks`` already
    treats those lines as fences.
    """
    body = line.strip()
    if not body or body[0] not in "`~":
        return None
    char = body[0]
    length = 0
    for ch in body:
        if ch != char:
            break
        length += 1
    if length < 3:
        return None
    return char, length, _leading_indent(line)


def _is_closing_fence(
    line: str, char: str, open_length: int, open_indent: int
) -> bool:
    """A closer matches the opener and is not indented past the fence.

    CommonMark allows at most three spaces. A nested fence opened at four
    spaces may close at that same indent. A four-space fence line inside
    an unindented block is code, not a closer.
    """
    if _leading_indent(line) > max(3, open_indent):
        return False
    body = line.strip()
    if not body or body[0] != char:
        return False
    if body.rstrip(char) != "":
        return False
    return len(body) >= open_length


def _strip_inline_code(text: str) -> str:
    """Remove inline-code spans so HTML comments inside them are ignored."""
    spans = _inline_code_spans(text)
    if not spans:
        return text
    out: list[str] = []
    last = 0
    for start, end in spans:
        out.append(text[last:start])
        last = end
    out.append(text[last:])
    return "".join(out)


def _mdx_prose(text: str) -> str:
    """Return MDX text with fenced blocks and inline code removed."""
    parts: list[str] = []
    fence_char = ""
    fence_length = 0
    fence_indent = 0
    for line in text.splitlines(keepends=True):
        if fence_length == 0:
            opener = _opening_fence(line)
            if opener is not None:
                fence_char, fence_length, fence_indent = opener
                continue
            parts.append(_strip_inline_code(line))
        elif _is_closing_fence(line, fence_char, fence_length, fence_indent):
            fence_char = ""
            fence_length = 0
            fence_indent = 0
    return "".join(parts)


def _strip_translator_leaks(text: str, *, mdx: bool) -> str:
    """Drop leaked translator-instruction lines from a committed translation.

    These lines are not translations of the English source. Incremental
    reuse would otherwise keep them forever, because the EN section hash
    does not change when the model echoed the prompt.
    """
    out: list[str] = []
    fence_char = ""
    fence_length = 0
    fence_indent = 0
    for line in text.splitlines(keepends=True):
        opener = _opening_fence(line)
        if fence_length == 0:
            if opener is not None:
                fence_char, fence_length, fence_indent = opener
            elif _line_is_translator_leak(line, mdx=mdx):
                continue
        elif _is_closing_fence(line, fence_char, fence_length, fence_indent):
            fence_char = ""
            fence_length = 0
            fence_indent = 0
        out.append(line)
    return "".join(out)


def repair_translator_leaks(target_locales: list[str] | None = None) -> list[Path]:
    """Strip leaked translator instructions from generated locale files.

    Does not call the LLM and does not invent translations: it only removes
    prompt echoes that were never in the English source. Safe to run when
    FAST_LLM_API_KEY / LLM_API_KEY is missing.
    """
    locales = target_locales or discover_locales()
    written: list[Path] = []
    docs_dir = ROOT / "docs"
    for locale in locales:
        locale_dir = docs_dir / locale
        if locale_dir.exists():
            for path in sorted(locale_dir.rglob("*.mdx")):
                original = path.read_text(encoding="utf-8")
                repaired = _strip_translator_leaks(original, mdx=True)
                if repaired != original:
                    path.write_text(repaired, encoding="utf-8")
                    written.append(path)
                    tprint(f"  [{locale}] {path.relative_to(ROOT)}: stripped translator leak")
        readme = ROOT / f"README.{locale}.md"
        if readme.exists():
            original = readme.read_text(encoding="utf-8")
            repaired = _strip_translator_leaks(original, mdx=False)
            if repaired != original:
                readme.write_text(repaired, encoding="utf-8")
                written.append(readme)
                tprint(f"  [{locale}] {readme.name}: stripped translator leak")
    return written


# ---------------------------------------------------------------------------
# CommonMark emphasis closers vs CJK
# ---------------------------------------------------------------------------
#
# CommonMark will not treat `**` as a closer when it is preceded by punctuation
# and followed by a letter (`**句子。**其余`, `**label：**其余`, `**code)**를`).
# English sources put a space after the closer (`**Sentence.** Rest`); CJK
# translations drop it as typesetting. The asterisks then render as literal
# text on Mintlify. Insert that space back — it is markdown syntax, not prose.

_CM_ASCII_PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_STRONG_PAIR_RE = re.compile(r"\*\*(.+?)\*\*")
_EM_PAIR_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")


def _is_cm_punct(ch: str) -> bool:
    if ch in _CM_ASCII_PUNCT:
        return True
    return unicodedata.category(ch).startswith("P")


def _is_cm_ws(ch: str) -> bool:
    return ch in " \t\n\r\f" or unicodedata.category(ch) == "Zs"


def _inline_code_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    i = 0
    while True:
        start = text.find("`", i)
        if start < 0:
            break
        end = text.find("`", start + 1)
        if end < 0:
            break
        spans.append((start, end + 1))
        i = end + 1
    return spans


def _span_fully_inside(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(a <= start and end <= b for a, b in spans)


def _insert_closer_spaces(text: str, pattern: re.Pattern[str]) -> str:
    """Insert a space after a matched closer that is not CommonMark-right-flanking."""
    code_spans = _inline_code_spans(text)
    out: list[str] = []
    last = 0
    for match in pattern.finditer(text):
        if _span_fully_inside(match.start(), match.end(), code_spans):
            continue
        inner = match.group(1)
        nxt = text[match.end()] if match.end() < len(text) else ""
        if not inner or not nxt:
            continue
        if not _is_cm_punct(inner[-1]):
            continue
        if _is_cm_ws(nxt) or _is_cm_punct(nxt):
            continue
        out.append(text[last : match.end()])
        out.append(" ")
        last = match.end()
    out.append(text[last:])
    return "".join(out)


def _fix_md_emphasis_closers(text: str) -> str:
    """Make CJK `**bold。**rest` parse as bold under CommonMark.

    Fenced code and JSX comments are left untouched. Inline code may sit
    *inside* a bold span (`**`name`**는`) and still needs the space; a
    `**` pair that lives entirely inside backticks is left alone.
    Idempotent: a second pass sees the inserted space and no-ops.
    """
    shielded, code_blocks = _shield_code_blocks(text)
    shielded, jsx_comments = _shield_jsx_comments(shielded)
    fixed = _insert_closer_spaces(shielded, _STRONG_PAIR_RE)
    fixed = _insert_closer_spaces(fixed, _EM_PAIR_RE)
    if jsx_comments:
        fixed = _restore_jsx_comments(fixed, jsx_comments)
    if code_blocks:
        fixed = _restore_code_blocks(fixed, code_blocks)
    return fixed


# ---------------------------------------------------------------------------
# .env loader
# ---------------------------------------------------------------------------

def load_dotenv(env_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not env_path.exists():
        return result
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        for quote in ('"', "'"):
            if value.startswith(quote) and value.endswith(quote) and len(value) >= 2:
                value = value[1:-1]
                break
        else:
            if " #" in value:
                value = value[: value.index(" #")].strip()
        result[key] = value
    return result


def _env(dotenv: dict[str, str], *keys: str, default: str = "") -> str:
    for key in keys:
        val = os.environ.get(key) or dotenv.get(key, "")
        if val:
            return val
    return default


def load_llm_config() -> dict[str, str]:
    dotenv = load_dotenv(ROOT / ".env")
    return {
        "api_key": _env(dotenv, "FAST_LLM_API_KEY", "LLM_API_KEY"),
        "base_url": _env(dotenv, "FAST_LLM_BASE_URL", "LLM_BASE_URL", default="https://api.openai.com/v1"),
        "model": _env(dotenv, "FAST_LLM_MODEL", "LLM_MODEL", default="gpt-4o-mini"),
    }


# ---------------------------------------------------------------------------
# Provider resolution (mirrors src/fim_one/core/model/openai_compatible.py)
# ---------------------------------------------------------------------------

KNOWN_DOMAINS: dict[str, str] = {
    "api.openai.com": "openai",
    "anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "gemini",
    "api.deepseek.com": "deepseek",
    "api.mistral.ai": "mistral",
}

PATH_PROVIDER_HINTS: dict[str, str] = {
    "/claude": "anthropic",
    "/anthropic": "anthropic",
    "/gemini": "gemini",
}


def _resolve_litellm_model(base_url: str, model: str) -> tuple[str, str | None]:
    """Map (base_url, model) to (litellm_model_string, optional api_base)."""
    for domain, prov in KNOWN_DOMAINS.items():
        if domain in base_url:
            return f"{prov}/{model}", None
    for path_segment, prov in PATH_PROVIDER_HINTS.items():
        if path_segment in base_url:
            return f"{prov}/{model}", base_url
    return f"openai/{model}", base_url


# ---------------------------------------------------------------------------
# LLM call via LiteLLM (handles Anthropic, OpenAI, etc. automatically)
# ---------------------------------------------------------------------------

class KeyRefused(BaseException):
    """The provider refused the API key itself (wrong, expired, disabled).

    Every further call will get the same answer, so the run stops: nothing
    is retried and nothing is written. A ``BaseException`` on purpose: the
    file and section workers catch ``Exception`` to fall back to English for
    the one piece that failed, and a refused key must not be turned into
    hundreds of English fallbacks saved as if they were translations.
    """


# Set by the first call the provider refuses; the calls still waiting for
# their turn then stop without asking.
_key_refused = threading.Event()


def llm_chat(config: dict[str, str], system_prompt: str, user_content: str, temperature: float = 0.3) -> str:
    if _api_semaphore is not None:
        _api_semaphore.acquire()
    try:
        if _key_refused.is_set():
            raise KeyRefused("the API key was refused earlier in this run")
        return _llm_chat_inner(config, system_prompt, user_content, temperature)
    finally:
        if _api_semaphore is not None:
            _api_semaphore.release()


def _model_accepts_temperature(model: str) -> bool:
    """OpenAI reasoning models (gpt-5 and later, o-series) reject any
    non-default ``temperature`` with a 400, so the parameter must be omitted
    for them."""
    name = model.rsplit("/", 1)[-1].lower()
    return not (
        re.match(r"gpt-[5-9](?!\d)", name) is not None
        or re.match(r"^o[1-9](-|$)", name) is not None
    )


def _llm_chat_inner(config: dict[str, str], system_prompt: str, user_content: str, temperature: float = 0.3) -> str:
    import random

    litellm_model, api_base = _resolve_litellm_model(config["base_url"], config["model"])

    kwargs: dict[str, Any] = {
        "model": litellm_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    if _model_accepts_temperature(config["model"]):
        kwargs["temperature"] = temperature
    if config.get("api_key"):
        kwargs["api_key"] = config["api_key"]
    if api_base:
        kwargs["api_base"] = api_base

    last_exc: Exception = RuntimeError("no attempts made")
    for attempt in range(4):
        if attempt > 0:
            backoff = (2 ** attempt) + random.uniform(0, 1)
            time.sleep(backoff)
        try:
            response = litellm.completion(**kwargs)
            content = response.choices[0].message.content
            if not isinstance(content, str) or not content.strip():
                # Empty/contentless reply — treat as a failed attempt and retry
                # rather than handing a None downstream.
                raise RuntimeError("LLM returned no text content")
            return content
        except (
            litellm.exceptions.AuthenticationError,
            litellm.exceptions.PermissionDeniedError,
        ) as exc:
            # Not a failure of this request: the key is what was refused.
            _key_refused.set()
            raise KeyRefused(str(exc)) from exc
        except Exception as exc:
            last_exc = exc
            continue

    raise last_exc


# ---------------------------------------------------------------------------
# JSON flattening helpers
# ---------------------------------------------------------------------------

def flatten_json(obj: Any, prefix: str = "") -> dict[str, str]:
    """Flatten nested dict/list to dotted-key → string-value pairs.

    Arrays are indexed with [0], [1], etc.:
        examples.react[0].text → "Find the top 5..."
    """
    result: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            full_key = f"{prefix}.{k}" if prefix else k
            if isinstance(v, (dict, list)):
                result.update(flatten_json(v, full_key))
            elif isinstance(v, str):
                result[full_key] = v
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            full_key = f"{prefix}[{i}]"
            if isinstance(v, (dict, list)):
                result.update(flatten_json(v, full_key))
            elif isinstance(v, str):
                result[full_key] = v
    return result


import re as _re

_ARRAY_INDEX_RE = _re.compile(r"\[(\d+)\]")


def unflatten_json(flat: dict[str, str]) -> dict[str, Any]:
    """Reconstruct nested dict/list from dotted-key → value pairs.

    Keys like 'a.b[0].c' are split into path segments: ['a', 'b', '[0]', 'c'].
    Numeric [N] segments create/extend lists; others create dicts.
    """
    root: dict[str, Any] = {}

    def _set(path_parts: list[str], value: str) -> None:
        node: Any = root
        for i, part in enumerate(path_parts[:-1]):
            next_part = path_parts[i + 1]
            next_is_index = next_part.startswith("[")
            m = _ARRAY_INDEX_RE.fullmatch(part)
            if m:
                idx = int(m.group(1))
                while len(node) <= idx:
                    node.append([] if next_is_index else {})
                node = node[idx]
            else:
                if part not in node:
                    node[part] = [] if next_is_index else {}
                node = node[part]
        # Set the leaf
        last = path_parts[-1]
        m = _ARRAY_INDEX_RE.fullmatch(last)
        if m:
            idx = int(m.group(1))
            while len(node) <= idx:
                node.append(None)
            node[idx] = value
        else:
            node[last] = value

    for dotted_key, value in flat.items():
        # Split "a.b[0].c[1]" → ["a", "b", "[0]", "c", "[1]"]
        parts: list[str] = []
        for segment in dotted_key.split("."):
            # Split "react[0]" → ["react", "[0]"]
            tokens = _ARRAY_INDEX_RE.split(segment)
            for j, tok in enumerate(tokens):
                if tok:
                    parts.append(f"[{tok}]" if j % 2 == 1 else tok)
        _set(parts, value)

    return root


# ---------------------------------------------------------------------------
# Locale discovery
# ---------------------------------------------------------------------------

#: Every target locale, whether or not its output exists yet. A new locale is
#: added here; its files are written on the first run that covers them (for a
#: full backfill: ``--all --locale <code>``).
TARGET_LOCALES: tuple[str, ...] = ("zh", "zh-TW", "ja", "ko", "de", "fr")

#: Locales translated for the UI (frontend/messages) only. Docs MDX and the
#: README are skipped for them until the docs site lists the locale in
#: scripts/build-docs-nav.py.
UI_ONLY_LOCALES: frozenset[str] = frozenset({"zh-TW"})

#: Locales written in CJK scripts (drives the untranslated-English checks).
_CJK_LOCALES: frozenset[str] = frozenset({"zh", "zh-TW", "ja", "ko"})

#: How the locale is named in prompts where the bare code is ambiguous.
_LOCALE_PROMPT_NAMES: dict[str, str] = {
    "zh-TW": "Traditional Chinese as written in Taiwan (zh-TW)",
}

#: Example renderings for the "you left English in" retry prompt, per locale.
_CJK_RETRY_EXAMPLES: dict[str, str] = {
    "zh": "'KB Assistant' → '知识库助手', 'Knowledge Base' → '知识库', 'Settings' → '设置', 'Assistant' → '助手'",
    "zh-TW": "'KB Assistant' → '知識庫助理', 'Knowledge Base' → '知識庫', 'Settings' → '設定', 'Assistant' → '助理'",
}


def prompt_locale(locale: str) -> str:
    """The locale as written into a system prompt."""
    return _LOCALE_PROMPT_NAMES.get(locale, locale)


def discover_locales() -> list[str]:
    """Target locales: ``TARGET_LOCALES`` plus any extra output directory."""
    found: set[str] = set(TARGET_LOCALES)
    messages_dir = ROOT / "frontend" / "messages"
    if messages_dir.exists():
        found.update(d.name for d in messages_dir.iterdir() if d.is_dir() and d.name != "en")
    return sorted(found)


# ---------------------------------------------------------------------------
# Staged file detection
# ---------------------------------------------------------------------------

def get_staged_en_files() -> list[Path]:
    try:
        result = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True, check=True, cwd=ROOT,
        )
    except subprocess.CalledProcessError:
        return []

    locale_dirs = discover_locales()
    docs_locale_prefixes = tuple(f"docs/{loc}/" for loc in locale_dirs) + ("docs/en/",)

    paths: list[Path] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        p = Path(line)
        if str(p).startswith("frontend/messages/en/") and p.suffix == ".json":
            paths.append(ROOT / p)
        elif str(p).startswith("docs/") and p.suffix == ".mdx":
            if not str(p).startswith(docs_locale_prefixes):
                paths.append(ROOT / p)
        elif line == "README.md":
            paths.append(ROOT / p)
    return paths


# ---------------------------------------------------------------------------
# JSON translation
# ---------------------------------------------------------------------------

_GLOSSARY_PATH = ROOT / "scripts" / "translation-glossary.md"


def _load_glossary() -> str:
    """Load the translation glossary. Returns a prompt-injectable section.

    The glossary is the single source of truth for translation rules — terms
    that stay English, canonical translations per locale, and style rules.
    Edit translation-glossary.md to change behavior; never edit locale files
    directly.

    Braces are doubled so the returned string is safe to pass through
    `str.format(locale=...)` alongside the rest of the system prompt — the
    glossary is free to contain JSON-ish `{key}` snippets or placeholder
    examples like `{variable}` without colliding with format substitution.
    """
    try:
        content = _GLOSSARY_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    escaped = content.replace("{", "{{").replace("}", "}}")
    return (
        "\n\n---\n\n"
        "TRANSLATION GLOSSARY (authoritative — follow every rule strictly):\n\n"
        f"{escaped}\n"
    )


_GLOSSARY = _load_glossary()


_JSON_SYSTEM_PROMPT = (
    "You are a professional software localisation expert for an AI platform. "
    "Your task is to translate UI string values from English to {locale}.\n"
    "\n"
    "Structural rules (these are orthogonal to the glossary below):\n"
    "- Translate ONLY the values, never the keys.\n"
    "- Preserve all placeholder tokens literally, e.g. {{name}}, {{count}}, {{0}}.\n"
    "- Keep HTML tags intact.\n"
    "- Return ONLY a valid JSON object mapping the same keys to their translated values. "
    "No markdown fences, no extra text — pure JSON only.\n"
    + _GLOSSARY
)


def translate_json_file(src_path: Path, locale: str, config: dict[str, str], force: bool = False, batch_size: int = 4000) -> Path | None:
    """Translate a JSON i18n file with full change detection: add, modify, delete.

    Uses .translation-hashes.json to store EN source hashes per key.
    - Added key: EN key not in target → translate
    - Modified key: EN value hash differs from cached hash → retranslate
    - Deleted key: target key not in EN source → remove from target
    - Unchanged: EN hash matches cache → skip
    """
    filename = src_path.name
    target_path = ROOT / "frontend" / "messages" / locale / filename
    cache_key = f"json_hashes/{filename}"

    try:
        src_data: Any = json.loads(src_path.read_text(encoding="utf-8"))
    except Exception as exc:
        tprint(f"  [{locale}] {filename}: ERROR reading source — {exc}")
        return None

    src_flat = flatten_json(src_data)

    # Load existing target translations
    existing_flat: dict[str, str] = {}
    if target_path.exists():
        try:
            existing_flat = flatten_json(json.loads(target_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    # Load cached EN source hashes: {key: hash_of_en_value}
    stored_hashes: dict[str, str] = _hashes_get_json(cache_key, locale)

    # Classify each key
    to_translate: dict[str, str] = {}  # keys needing (re)translation
    added = modified = stale = deleted = unchanged = 0

    for key, en_value in src_flat.items():
        en_hash = _hash(en_value)
        existing_value = existing_flat.get(key)
        if force:
            to_translate[key] = en_value
        elif key not in existing_flat:
            to_translate[key] = en_value
            added += 1
        elif stored_hashes.get(key) != en_hash:
            # EN value changed since last translation → retranslate
            to_translate[key] = en_value
            modified += 1
        elif (
            locale in _CJK_LOCALES
            and existing_value is not None
            and len(existing_value) > 3
            and _check_untranslated(existing_value, locale)
        ):
            # Target value is still English (no CJK) despite hash match →
            # stale cache or earlier fallback; force retranslation.
            to_translate[key] = en_value
            stale += 1
        else:
            unchanged += 1

    # Detect deleted keys (in target but not in EN source)
    deleted_keys = set(existing_flat.keys()) - set(src_flat.keys())
    deleted = len(deleted_keys)

    if not to_translate and not deleted_keys and not force:
        tprint(f"  [{locale}] {filename}: up to date ({unchanged} keys)")
        return None

    # Log what's happening
    parts = []
    if force:
        parts.append(f"force {len(to_translate)} keys")
    else:
        if added:
            parts.append(f"+{added} new")
        if modified:
            parts.append(f"~{modified} modified")
        if stale:
            parts.append(f"!{stale} stale-en")
        if deleted:
            parts.append(f"-{deleted} deleted")
        if unchanged:
            parts.append(f"{unchanged} unchanged")
    tprint(f"  [{locale}] {filename}: {', '.join(parts)}")

    # Translate new/modified keys in batches, sized by character length.
    # ~4000 chars ≈ ~1500 tokens input → ~2000 tokens output (safe for most models).
    MAX_BATCH_CHARS = batch_size
    translated: dict[str, str] = {}
    if to_translate:
        system = _JSON_SYSTEM_PROMPT.format(locale=prompt_locale(locale))

        def _split_into_batches(items: list[tuple[str, str]]) -> list[dict[str, str]]:
            batches: list[dict[str, str]] = []
            current: dict[str, str] = {}
            current_chars = 0
            for key, value in items:
                entry_chars = len(key) + len(value) + 10
                if current and current_chars + entry_chars > MAX_BATCH_CHARS:
                    batches.append(current)
                    current = {}
                    current_chars = 0
                current[key] = value
                current_chars += entry_chars
            if current:
                batches.append(current)
            return batches

        def _parse_response(response_text: str) -> dict[str, str]:
            cleaned = response_text.strip()
            if cleaned.startswith("```"):
                lines = cleaned.splitlines()
                inner = lines[1:] if lines[0].startswith("```") else lines
                if inner and inner[-1].strip() == "```":
                    inner = inner[:-1]
                cleaned = "\n".join(inner)
            raw = json.loads(cleaned)
            # A non-object reply, or one carrying nested/non-string values, is
            # unusable. Raising JSONDecodeError routes it into the existing
            # split-and-retry path instead of poisoning the merged output.
            if not isinstance(raw, dict):
                raise json.JSONDecodeError("expected a JSON object", cleaned, 0)
            parsed: dict[str, str] = {}
            for k, v in raw.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raise json.JSONDecodeError("expected string values", cleaned, 0)
                parsed[k] = v
            return parsed

        def _translate_batch(batch: dict[str, str], depth: int = 0) -> dict[str, str]:
            """Translate a batch; on JSON parse failure, split in half and retry."""
            try:
                response_text = llm_chat(config, system, json.dumps(batch, ensure_ascii=False))
            except Exception as exc:
                tprint(f"  [{locale}] {filename}: WARNING — LLM error ({len(batch)} keys): {exc}")
                return {}
            try:
                return _parse_response(response_text)
            except json.JSONDecodeError:
                if len(batch) <= 2:
                    tprint(f"  [{locale}] {filename}: WARNING — {len(batch)} key(s) failed JSON parse, skipping")
                    return {}
                # Split in half and retry
                items = list(batch.items())
                mid = len(items) // 2
                tprint(f"  [{locale}] {filename}: batch parse failed, splitting {len(batch)} → {mid}+{len(items)-mid} and retrying")
                left = _translate_batch(dict(items[:mid]), depth + 1)
                right = _translate_batch(dict(items[mid:]), depth + 1)
                return {**left, **right}

        batches = _split_into_batches(list(to_translate.items()))
        total_batches = len(batches)

        for batch_idx, batch in enumerate(batches):
            if total_batches > 1:
                tprint(f"  [{locale}] {filename}: batch {batch_idx + 1}/{total_batches} ({len(batch)} keys)")
            result = _translate_batch(batch)
            translated.update(result)

        # CJK detection: retry keys that appear untranslated (no CJK chars)
        if locale in _CJK_LOCALES:
            untranslated_keys: dict[str, str] = {}
            for key, value in translated.items():
                # Skip very short values (≤3 chars) — may legitimately be ASCII (e.g. "OK")
                if len(value) <= 3:
                    continue
                if _check_untranslated(value, locale):
                    untranslated_keys[key] = to_translate[key]
            if untranslated_keys:
                tprint(f"  [{locale}] {filename}: {len(untranslated_keys)} key(s) appear untranslated, retrying with stronger prompt")
                target_name = prompt_locale(locale)
                examples = _CJK_RETRY_EXAMPLES.get(locale, _CJK_RETRY_EXAMPLES["zh"] + " in zh")
                stronger_system = system + (
                    f"\n\nCRITICAL: You MUST translate ALL values to {target_name}. "
                    f"Do NOT keep English text. Every value must contain {target_name} characters. "
                    f"For example: {examples}."
                )
                retry_batches = _split_into_batches(list(untranslated_keys.items()))
                for rb_idx, rb in enumerate(retry_batches):
                    try:
                        response_text = llm_chat(config, stronger_system, json.dumps(rb, ensure_ascii=False))
                        retry_result = _parse_response(response_text)
                        # Only accept retried values that actually contain CJK now
                        accepted = 0
                        for rk, rv in retry_result.items():
                            if _CJK_PATTERN.search(rv):
                                translated[rk] = rv
                                accepted += 1
                        if accepted:
                            tprint(f"  [{locale}] {filename}: retry fixed {accepted}/{len(rb)} key(s)")
                    except Exception as exc:
                        tprint(f"  [{locale}] {filename}: WARNING — retry failed: {exc}")

    # If nothing was successfully translated at all, don't write a broken file
    if not translated and not existing_flat:
        tprint(f"  [{locale}] {filename}: all batches failed, skipping file (will retry next run)")
        return None

    # Merge: existing + successful translations, remove deleted keys
    merged_flat = {**existing_flat, **translated}
    for key in deleted_keys:
        merged_flat.pop(key, None)
    # Fill missing keys with EN fallback (these won't be cached as "done")
    for k, v in src_flat.items():
        if k not in merged_flat:
            merged_flat[k] = v

    # Cache hashes ONLY for keys that have real translations (not EN fallback).
    # A key queued for retranslation whose batch failed still sits in
    # existing_flat holding its *previous* translation. Caching the new EN hash
    # for it would freeze the outdated wording in forever, so drop those.
    failed_keys = set(to_translate.keys()) - set(translated.keys())
    successfully_translated_keys = (
        set(existing_flat.keys()) | set(translated.keys())
    ) - failed_keys
    new_hashes = {key: _hash(src_flat[key]) for key in successfully_translated_keys if key in src_flat}
    if new_hashes:
        _hashes_put_json(cache_key, locale, new_hashes)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(unflatten_json(merged_flat), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    failed_count = len(src_flat) - len(successfully_translated_keys)
    if failed_count > 0:
        tprint(f"  [{locale}] {filename}: saved ({failed_count} keys kept EN — will retry next run)")
    else:
        tprint(f"  [{locale}] {filename}: saved")
    return target_path


# ---------------------------------------------------------------------------
# MDX structural validation — catches LLM hallucinations before they ship
# ---------------------------------------------------------------------------

def _validate_mdx_section(en: str, translated: str) -> list[str]:
    """Validate a translated MDX section against its EN source.

    Catches three classes of LLM translation errors:
    1. Broken code fences (extra/missing ```) — causes { in code to leak as JSX
    2. Hallucinated headings (extra ## sections not in EN)
    3. Bare { outside code blocks (MDX parses these as JSX expressions)

    Returns a list of issue descriptions; empty list = OK.
    """
    issues: list[str] = []

    # 1. Code fence balance: EN and translation must have the same count
    en_fences = sum(1 for line in en.splitlines() if line.startswith("```"))
    tr_fences = sum(1 for line in translated.splitlines() if line.startswith("```"))
    if en_fences != tr_fences:
        issues.append(f"fence count: EN={en_fences} vs translated={tr_fences}")

    # 2. Heading count: translation must not add extra headings
    en_headings = len(_re.findall(r"^#{1,6}\s", en, _re.MULTILINE))
    tr_headings = len(_re.findall(r"^#{1,6}\s", translated, _re.MULTILINE))
    if tr_headings > en_headings:
        issues.append(f"extra headings: EN={en_headings} vs translated={tr_headings}")

    # 3. Bare { outside code blocks must not exceed EN count
    def _count_bare_braces(text: str) -> int:
        in_code = False
        count = 0
        for line in text.splitlines():
            if line.startswith("```"):
                in_code = not in_code
            elif not in_code and "{" in line:
                stripped = line.lstrip()
                if not stripped.startswith(("import ", "export ", "<")):
                    count += 1
        return count

    en_braces = _count_bare_braces(en)
    tr_braces = _count_bare_braces(translated)
    if tr_braces > en_braces:
        issues.append(f"extra bare braces: EN={en_braces} vs translated={tr_braces}")

    # 4. Translator internals / HTML comments. MDX cannot parse `<!--`.
    artifact = _translator_artifact_issue(
        translated, allow_html_comments="<!--" in _mdx_prose(en)
    )
    if artifact:
        issues.append(artifact)

    return issues


# CJK character detection — catches LLM returning English verbatim for CJK locales
_CJK_PATTERN = _re.compile(r'[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff\uac00-\ud7af]')

def _check_untranslated(text: str, locale: str) -> bool:
    """Return True if the text appears untranslated for the given locale.

    For CJK locales (zh, ja, ko), checks whether the non-code prose contains
    any target-script characters.  If zero CJK characters are found, the LLM
    likely echoed the English source back unchanged — a common failure mode
    when sections are dense with technical terms.
    """
    if locale not in _CJK_LOCALES:
        return False
    # Strip code blocks and inline code before checking
    stripped = _re.sub(r'```[\s\S]*?```', '', text)
    stripped = _re.sub(r'`[^`]+`', '', stripped)
    # Strip markdown table alignment rows (e.g. |---|---|)
    stripped = _re.sub(r'^\|[-:\s|]+\|$', '', stripped, flags=_re.MULTILINE)
    # If there is meaningful prose left, it should contain CJK characters
    prose = stripped.strip()
    if not prose:
        return False  # section is all code — nothing to translate
    if _CJK_PATTERN.search(prose):
        return False  # already contains target-script characters → translated
    # No CJK found. Only treat this as a failed translation when the prose
    # actually contains translatable English words. Heading-only sections like
    # "## [v0.8.6] - 2026-05-08" are pure version tags / dates / punctuation with
    # nothing to translate — they correctly stay byte-identical across locales.
    # Flagging them as untranslated makes them fail validation, get stored with
    # the empty-hash sentinel, and re-attempt on EVERY run forever (they can
    # never gain CJK characters), which silently inflates every commit by dozens
    # of wasted LLM calls. Require at least one real word (≥2 ASCII letters).
    if not _re.search(r"[A-Za-z]{2,}", prose):
        return False
    return True


# ---------------------------------------------------------------------------
# Section-based translation (shared by MDX + README)
# Sections within a file are translated concurrently.
# ---------------------------------------------------------------------------

def _translate_sections(
    src_path: Path,
    content: str,
    locale: str,
    config: dict[str, str],
    system_prompt: str,
    cache_key: str,
    inner_workers: int = 5,
    force: bool = False,
    validate_fn: Callable[[str, str], list[str]] | None = None,
    target_path: Path | None = None,
) -> str:
    sections = _split_sections(content)
    hashes = [_hash(s) for s in sections]
    total = len(sections)

    # Build a content-addressed reuse map {EN-section-hash: committed-translation}
    # from the previously committed output. The stored EN hashes and the committed
    # translated sections were written together on the prior run, so they align
    # positionally — zipping them reconstructs which translation belongs to which
    # EN section. This is the "output-aware" part: reuse comes from the committed
    # translated file, not a stored-translation cache.
    #
    # Matching by CONTENT (hash) rather than by POSITION means inserting, deleting,
    # or reordering a section only re-translates the genuinely new/changed sections
    # instead of the whole file. Adding a heading like "## [v0.8.8]" used to shift
    # every section index and force a full retranslation of the entire
    # changelog/roadmap (hundreds of LLM calls per cut-release).
    reuse_map: dict[str, str] = {}
    if not force and target_path is not None and target_path.exists():
        try:
            out_sections = _split_sections(target_path.read_text(encoding="utf-8"))
        except Exception:
            out_sections = []
        stored_hashes = _hashes_get_sections(cache_key, locale)
        if stored_hashes is not None and len(stored_hashes) == len(out_sections):
            for h_old, translated_old in zip(stored_hashes, out_sections):
                if h_old:  # skip empty-sentinel (previously-failed) sections
                    reuse_map[h_old] = translated_old

    cached: dict[int, str] = {}
    to_translate: dict[int, str] = {}
    for i, (section, h) in enumerate(zip(sections, hashes)):
        reused = reuse_map.get(h)
        if reused is not None and _translator_artifact_issue(
            reused,
            allow_html_comments=_source_allows_html_comments(src_path, section),
        ):
            # A previous run cached a prompt echo. Retranslate instead of
            # shipping HTML comments that Mintlify cannot parse.
            reused = None
        if reused is not None:
            cached[i] = reused   # reuse committed translation verbatim
        else:
            to_translate[i] = section

    hits = len(cached)
    failed_indices: set[int] = set()

    if to_translate:
        tprint(f"  [{locale}] {src_path.name}: {len(to_translate)}/{total} sections to translate, {hits} cached")

        max_attempts = 3 if validate_fn else 1

        def _translate_one(idx: int, section: str) -> tuple[int, str | None]:
            # Shield code blocks first (fenced ``` blocks may themselves contain
            # JSX-comment-looking text we shouldn't touch), then JSX comments
            # (invisible dev/-pointer hints in MDX files).
            shielded, code_blocks = _shield_code_blocks(section)
            shielded, jsx_comments = _shield_jsx_comments(shielded)
            content_to_translate = shielded
            if code_blocks or jsx_comments:
                notes: list[str] = []
                if code_blocks:
                    notes.append(
                        "@@CODE_BLOCK_N@@ tokens stand for pre-extracted code blocks"
                    )
                if jsx_comments:
                    notes.append(
                        "@@JSX_N@@ tokens stand for pre-extracted JSX comments "
                        "(invisible MDX hints to internal dev/ docs — must stay verbatim "
                        "in the translated output)"
                    )
                content_to_translate = (
                    "IMPORTANT: " + "; ".join(notes) + ". "
                    "Copy each @@...@@ token through unchanged. "
                    "Do NOT translate, modify, drop, or invent them. "
                    "Do NOT repeat this instruction in the output. "
                    "Never emit HTML comments (<!-- -->); MDX rejects them.\n\n"
                    + shielded
                )

            # Shielded sections always earn retries: a mangled placeholder is
            # recoverable by re-asking, and the alternative (silently landing a
            # dev/ pointer on the wrong line) is worse than a second call.
            attempts_allowed = max_attempts
            if jsx_comments or code_blocks:
                attempts_allowed = max(attempts_allowed, 3)

            for attempt in range(attempts_allowed):
                try:
                    # On retry after untranslated detection, prepend a stronger hint
                    prompt_for_attempt = content_to_translate
                    if attempt > 0 and locale in _CJK_LOCALES:
                        prompt_for_attempt = (
                            f"CRITICAL: You MUST translate ALL natural-language text into {prompt_locale(locale)}. "
                            "Technical terms like MCP, JSON-RPC, SSE, API, CLI can stay in English, "
                            "but descriptions, labels, bullet text, and connecting phrases MUST be "
                            f"translated into {prompt_locale(locale)}. Do NOT return the English text unchanged.\n\n"
                            + content_to_translate
                        )
                    translated = llm_chat(config, system_prompt, prompt_for_attempt)
                    # Placeholder integrity MUST be checked before restoring —
                    # restore is positional and destroys the evidence, turning a
                    # moved token into a wrong-line pointer that still parses.
                    ph_issue = _check_placeholders(
                        translated, "JSX", len(jsx_comments)
                    ) or _check_placeholders(
                        translated, "CODE_BLOCK", len(code_blocks)
                    )
                    if ph_issue:
                        if attempt < attempts_allowed - 1:
                            tprint(f"  [{locale}] {src_path.name}: section {idx} placeholder integrity failed (attempt {attempt + 1}/{attempts_allowed}): {ph_issue} — retrying")
                            continue
                        tprint(f"  [{locale}] {src_path.name}: WARNING section {idx} placeholder integrity failed after {attempts_allowed} attempts: {ph_issue} — using EN fallback")
                        return idx, None
                    # Restore in reverse shield order: JSX comments first, then code blocks
                    if jsx_comments:
                        translated = _restore_jsx_comments(translated, jsx_comments)
                    if code_blocks:
                        translated = _restore_code_blocks(translated, code_blocks)
                    artifact = _translator_artifact_issue(
                        translated,
                        allow_html_comments=_source_allows_html_comments(
                            src_path, section
                        ),
                    )
                    if artifact:
                        if attempt < attempts_allowed - 1:
                            tprint(f"  [{locale}] {src_path.name}: section {idx} translator artifact leaked (attempt {attempt + 1}/{attempts_allowed}): {artifact} — retrying")
                            continue
                        tprint(f"  [{locale}] {src_path.name}: WARNING section {idx} translator artifact leaked after {attempts_allowed} attempts: {artifact} — using EN fallback")
                        return idx, None
                    # Preserve trailing whitespace from original section.
                    # LLMs often strip trailing newlines, which causes sections
                    # to be glued together (e.g. "...value).## Next Heading").
                    orig_stripped = section.rstrip()
                    trailing = section[len(orig_stripped):]
                    if trailing and not translated.endswith(trailing):
                        translated = translated.rstrip() + trailing
                    # Check if the LLM returned the English source untranslated
                    # (common with CJK locales on technical-term-dense sections)
                    if _check_untranslated(translated, locale):
                        if attempt < attempts_allowed - 1:
                            tprint(f"  [{locale}] {src_path.name}: section {idx} returned untranslated (attempt {attempt + 1}/{attempts_allowed}) — retrying")
                            continue
                        tprint(f"  [{locale}] {src_path.name}: WARNING section {idx} returned untranslated after {attempts_allowed} attempts — using EN fallback")
                        return idx, None
                    # Validate structural integrity if validator provided
                    if validate_fn:
                        issues = validate_fn(section, translated)
                        if issues:
                            detail = "; ".join(issues)
                            if attempt < attempts_allowed - 1:
                                tprint(f"  [{locale}] {src_path.name}: section {idx} validation failed (attempt {attempt + 1}/{attempts_allowed}): {detail} — retrying")
                                continue
                            tprint(f"  [{locale}] {src_path.name}: WARNING section {idx} failed validation after {attempts_allowed} attempts: {detail} — using EN fallback")
                            return idx, None
                    return idx, translated
                except Exception as exc:
                    tprint(f"  [{locale}] {src_path.name}: WARNING section {idx} failed — {exc}")
                    return idx, None  # None = failure, do NOT cache
            return idx, None  # unreachable, but satisfies type checker

        results: dict[int, str] = dict(cached)
        with ThreadPoolExecutor(max_workers=min(inner_workers, len(to_translate))) as ex:
            futures = {ex.submit(_translate_one, i, s): i for i, s in to_translate.items()}
            for future in as_completed(futures):
                idx, translated = future.result()
                if translated is not None:
                    results[idx] = translated
                else:
                    results[idx] = sections[idx]   # EN fallback
                    failed_indices.add(idx)
        if failed_indices:
            tprint(f"  [{locale}] {src_path.name}: {len(failed_indices)} section(s) kept EN (will retry next run)")
    else:
        tprint(f"  [{locale}] {src_path.name}: all {total} sections reused (output-aware)")
        results = dict(cached)
        failed_indices = set()

    # Persist the positional EN-hash list. For FALLBACK (failed) sections store an
    # empty-string sentinel ("" never equals a real 16-hex hash) so they retranslate
    # next run; reused + successfully-translated sections store their real EN hash.
    new_hash_list = ["" if i in failed_indices else hashes[i] for i in range(total)]
    _hashes_put_sections(cache_key, locale, new_hash_list)

    return "".join(results[i] for i in range(total))


# ---------------------------------------------------------------------------
# MDX translation
# ---------------------------------------------------------------------------

_MDX_SYSTEM_PROMPT = (
    "You are a professional technical documentation translator for an AI platform. "
    "Translate the following MDX documentation section from English to {locale}.\n"
    "\n"
    "Structural rules (these are orthogonal to the glossary below — violating any "
    "of these will break the documentation site):\n"
    "1. NEVER translate or modify content inside code blocks (``` ... ``` or ` ... `).\n"
    "2. NEVER translate import/export statements (lines starting with import or export).\n"
    "3. NEVER translate JSX component names, prop keys, or prop values that are paths or identifiers.\n"
    "4. NEVER translate variable placeholders like {{name}}, {{count}}, {{0}}.\n"
    "5. For frontmatter (--- ... ---): translate ONLY the VALUES of title, description, "
    "and sidebarTitle. Leave all other frontmatter keys and values untouched.\n"
    "6. Preserve ALL blank lines, heading levels, list markers, and MDX structure exactly.\n"
    "7. Keep a space after a closing `**` or `*` when the next character is a letter "
    "or digit (including CJK). `**句子。**其余` prints the asterisks as text; "
    "`**句子。** 其余` bolds. Do not drop the space that follows `**` in the English source.\n"
    "8. Return ONLY the translated content — no extra commentary, no markdown fences "
    "wrapping the output.\n"
    "9. NEVER emit HTML comments. MDX rejects them. Invisible "
    "notes in the source use JSX comments. Shield tokens look like @@CODE_BLOCK_0@@ "
    "and @@JSX_0@@ — copy those through unchanged and never repeat the translator "
    "instructions in the output.\n"
    + _GLOSSARY
)


# MDX files that cause Mintlify build failures when translated.
# These are kept as manually maintained placeholders linking to the EN version.
# Format: set of relative paths under docs/ (e.g. "configuration/model-management.mdx")
_MDX_TRANSLATE_SKIP: set[str] = set()


# Keep a Changelog's section headings are a closed set, but they reach the LLM
# as ~80 independent per-section calls, so the wording drifts: zh alone had
# 新增/已添加, 修复/已修复 and 变更/已更改/已变更, ja carried three Chinese
# 修复 headings, and every locale left a few untranslated as "### Added".
# A prompt rule alone cannot hold across that many calls — pin them instead.
_CHANGELOG_SECTIONS: dict[str, dict[str, str]] = {
    "Added": {"zh": "新增", "zh-TW": "新增", "ja": "追加", "ko": "추가", "de": "Hinzugefügt", "fr": "Ajouté"},
    "Changed": {"zh": "变更", "zh-TW": "變更", "ja": "変更", "ko": "변경", "de": "Geändert", "fr": "Modifié"},
    "Deprecated": {"zh": "弃用", "zh-TW": "棄用", "ja": "非推奨", "ko": "지원 중단", "de": "Veraltet", "fr": "Déprécié"},
    "Removed": {"zh": "移除", "zh-TW": "移除", "ja": "削除", "ko": "제거", "de": "Entfernt", "fr": "Supprimé"},
    "Fixed": {"zh": "修复", "zh-TW": "修復", "ja": "修正", "ko": "수정", "de": "Behoben", "fr": "Corrigé"},
    "Security": {"zh": "安全", "zh-TW": "安全", "ja": "セキュリティ", "ko": "보안", "de": "Sicherheit", "fr": "Sécurité"},
}


def _normalize_changelog_headings(en_content: str, translated: str, locale: str) -> str:
    """Rewrite changelog `### ` headings to their canonical per-locale term.

    Sections keep their source order through translation, so the Nth `### ` line
    in the output is the Nth in the EN source. Only the six Keep a Changelog
    section names are touched; any other H3 is left as the model wrote it. If the
    counts disagree the alignment is untrustworthy, so nothing is rewritten.
    """
    en_heads = [ln[4:].strip() for ln in en_content.splitlines() if ln.startswith("### ")]
    out_lines = translated.splitlines(keepends=True)
    out_idx = [i for i, ln in enumerate(out_lines) if ln.startswith("### ")]
    if len(en_heads) != len(out_idx):
        tprint(
            f"  [{locale}] changelog.mdx: WARNING — {len(out_idx)} H3 heading(s) "
            f"vs {len(en_heads)} in EN, leaving section headings as translated"
        )
        return translated
    for en_head, i in zip(en_heads, out_idx):
        canonical = _CHANGELOG_SECTIONS.get(en_head, {}).get(locale)
        if canonical:
            eol = "\n" if out_lines[i].endswith("\n") else ""
            out_lines[i] = f"### {canonical}{eol}"
    return "".join(out_lines)


def translate_mdx_file(src_path: Path, locale: str, config: dict[str, str], force: bool = False) -> Path | None:
    try:
        rel = src_path.relative_to(ROOT / "docs")
    except ValueError:
        tprint(f"  [{locale}] {src_path.name}: ERROR — not under docs/")
        return None

    if str(rel) in _MDX_TRANSLATE_SKIP:
        tprint(f"  [{locale}] {rel}: skipped (in _MDX_TRANSLATE_SKIP)")
        return None

    target_path = ROOT / "docs" / locale / rel

    try:
        content = src_path.read_text(encoding="utf-8")
    except Exception as exc:
        tprint(f"  [{locale}] {rel}: ERROR reading source — {exc}")
        return None

    system = _MDX_SYSTEM_PROMPT.format(locale=prompt_locale(locale))
    translated_content = _translate_sections(
        src_path, content, locale, config, system,
        cache_key=f"docs/{rel}", force=force,
        validate_fn=_validate_mdx_section,
        target_path=target_path,
    )

    if rel.as_posix() == "changelog.mdx":
        translated_content = _normalize_changelog_headings(content, translated_content, locale)

    translated_content = _fix_md_emphasis_closers(translated_content)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(translated_content, encoding="utf-8")
    tprint(f"  [{locale}] {rel}: saved")
    return target_path


# ---------------------------------------------------------------------------
# README translation
# ---------------------------------------------------------------------------

_README_SYSTEM_PROMPT = (
    "You are a professional technical writer and translator for an AI platform. "
    "Translate the following GitHub README section from English to {locale}.\n"
    "\n"
    "Structural rules (orthogonal to the glossary below):\n"
    "1. NEVER translate or modify content inside code blocks (``` ... ``` or ` ... `).\n"
    "2. NEVER translate shell commands, file paths, or environment variable names.\n"
    "3. NEVER translate badge markdown ([![...](...)]) or any markdown image/link URLs.\n"
    "4. NEVER translate HTML tags or attributes.\n"
    "5. Preserve ALL markdown structure: headings, lists, tables, bold, italic, links.\n"
    "6. Keep a space after a closing `**` or `*` when the next character is a letter "
    "or digit (including CJK). `**句子。**其余` prints the asterisks as text.\n"
    "7. Translate heading text, paragraph text, table cell text, and list item text.\n"
    "8. Return ONLY the translated content — no extra commentary.\n"
    + _GLOSSARY
)


def translate_readme_file(src_path: Path, locale: str, config: dict[str, str], force: bool = False) -> Path | None:
    target_path = src_path.parent / f"README.{locale}.md"

    try:
        content = src_path.read_text(encoding="utf-8")
    except Exception as exc:
        tprint(f"  [{locale}] README.md: ERROR reading source — {exc}")
        return None

    system = _README_SYSTEM_PROMPT.format(locale=prompt_locale(locale))
    translated = _translate_sections(
        src_path, content, locale, config, system,
        cache_key="README.md", force=force,
        validate_fn=_validate_mdx_section,
        target_path=target_path,
    )
    translated = _fix_md_emphasis_closers(translated)

    target_path.write_text(translated, encoding="utf-8")
    tprint(f"  [{locale}] README.md: saved → {target_path.name}")
    return target_path


# ---------------------------------------------------------------------------
# Source file enumeration helpers
# ---------------------------------------------------------------------------

def all_en_json_files() -> list[Path]:
    en_dir = ROOT / "frontend" / "messages" / "en"
    return sorted(en_dir.glob("*.json")) if en_dir.exists() else []


def all_en_mdx_files() -> list[Path]:
    docs_dir = ROOT / "docs"
    if not docs_dir.exists():
        return []
    locale_dirs = set(discover_locales()) | {"en"}
    results: list[Path] = []
    for mdx in docs_dir.rglob("*.mdx"):
        try:
            rel = mdx.relative_to(docs_dir)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] in locale_dirs:
            continue
        results.append(mdx)
    return sorted(results)



def resolve_explicit_files(file_args: list[str]) -> list[Path]:
    results: list[Path] = []
    for f in file_args:
        p = Path(f)
        if not p.is_absolute():
            p = ROOT / p
        if p.exists():
            results.append(p)
        else:
            tprint(f"  WARNING: file not found, skipping: {f}")
    return results


def seed_hashes(target_locales: list[str]) -> None:
    """One-time: populate .translation-hashes.json from EXISTING committed
    translations, without calling the LLM. Lets the first real incremental run
    reuse the already-committed outputs instead of retranslating everything.

    For each EN source + locale, record the EN hashes ONLY when a committed
    translation exists and (for MDX/README) its section count aligns with the
    EN section count. Misaligned/missing outputs are left unseeded so the first
    real run safely retranslates just those files.
    """
    seeded_json = seeded_mdx = seeded_readme = skipped = 0

    # JSON
    for src in all_en_json_files():
        try:
            src_flat = flatten_json(json.loads(src.read_text(encoding="utf-8")))
        except Exception:
            continue
        cache_key = f"json_hashes/{src.name}"
        for locale in target_locales:
            tgt = ROOT / "frontend" / "messages" / locale / src.name
            if not tgt.exists():
                continue
            try:
                tgt_flat = flatten_json(json.loads(tgt.read_text(encoding="utf-8")))
            except Exception:
                continue
            new_hashes = {k: _hash(v) for k, v in src_flat.items() if k in tgt_flat}
            if new_hashes:
                _hashes_put_json(cache_key, locale, new_hashes)
                seeded_json += 1

    # MDX
    for src in all_en_mdx_files():
        try:
            rel = src.relative_to(ROOT / "docs")
        except ValueError:
            continue
        if str(rel) in _MDX_TRANSLATE_SKIP:
            continue
        en_sections = _split_sections(src.read_text(encoding="utf-8"))
        cache_key = f"docs/{rel}"
        for locale in target_locales:
            tgt = ROOT / "docs" / locale / rel
            if not tgt.exists():
                continue
            try:
                out_sections = _split_sections(tgt.read_text(encoding="utf-8"))
            except Exception:
                continue
            if len(out_sections) == len(en_sections):
                _hashes_put_sections(cache_key, locale, [_hash(s) for s in en_sections])
                seeded_mdx += 1
            else:
                skipped += 1

    # README
    readme_src = ROOT / "README.md"
    if readme_src.exists():
        en_sections = _split_sections(readme_src.read_text(encoding="utf-8"))
        for locale in target_locales:
            tgt = readme_src.parent / f"README.{locale}.md"
            if not tgt.exists():
                continue
            try:
                out_sections = _split_sections(tgt.read_text(encoding="utf-8"))
            except Exception:
                continue
            if len(out_sections) == len(en_sections):
                _hashes_put_sections("README.md", locale, [_hash(s) for s in en_sections])
                seeded_readme += 1
            else:
                skipped += 1

    print(f"Seeded hashes: {seeded_json} JSON, {seeded_mdx} MDX, {seeded_readme} README "
          f"({skipped} skipped — count mismatch, will retranslate on first run)")


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Translate EN i18n JSON, docs MDX, and README to all target locales.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--all", action="store_true", help="Retranslate ALL EN source files.")
    mode_group.add_argument("--files", nargs="+", metavar="FILE", help="Translate specific files only.")
    mode_group.add_argument("--seed-hashes", action="store_true", dest="seed_hashes", help="Populate .translation-hashes.json from existing committed translations (no LLM).")
    mode_group.add_argument("--repair-leaks", action="store_true", dest="repair_leaks", help="Strip leaked translator instructions from locale docs/README (no LLM).")
    parser.add_argument("--locale", nargs="+", metavar="LOCALE", help="Override target locale(s).")
    parser.add_argument("--force", action="store_true", help="Force retranslation (JSON: all keys; MDX/README: ignore cache).")
    parser.add_argument("--concurrency", type=int, default=3, help="Max concurrent API calls to the LLM (default: 3).")
    parser.add_argument("--batch-size", type=int, default=4000, help="Max chars per JSON batch sent to LLM (default: 4000, lower if output truncates).")
    args = parser.parse_args()

    global _api_semaphore
    _api_semaphore = threading.Semaphore(args.concurrency)

    target_locales = args.locale or discover_locales()
    if not target_locales:
        print("No target locales found. Create a subdirectory under frontend/messages/ to add one.")
        sys.exit(0)

    if args.seed_hashes:
        seed_hashes(target_locales)
        _flush_hashes()
        sys.exit(0)

    if args.repair_leaks:
        repaired = repair_translator_leaks(target_locales)
        git_hook = os.environ.get("GIT_HOOK") == "1"
        if git_hook and repaired:
            subprocess.run(["git", "add", "--"] + [str(p) for p in repaired], check=True, cwd=ROOT)
        print(f"Repaired {len(repaired)} file(s).")
        sys.exit(0)

    config = load_llm_config()
    if not config["api_key"]:
        print("ERROR: No API key found. Set FAST_LLM_API_KEY or LLM_API_KEY in .env or environment.")
        sys.exit(1)

    print(f"Translating to: {', '.join(target_locales)} via {config['model']} (concurrency={args.concurrency})")

    readme_src = ROOT / "README.md"

    if args.all:
        json_files = all_en_json_files()
        mdx_files = all_en_mdx_files()
        readme_files = [readme_src] if readme_src.exists() else []
        force = True
    elif args.files:
        explicit = resolve_explicit_files(args.files)
        json_files = [p for p in explicit if p.suffix == ".json"]
        mdx_files = [p for p in explicit if p.suffix == ".mdx"]
        readme_files = [p for p in explicit if p.name == "README.md"]
        force = args.force
    else:
        staged = get_staged_en_files()
        json_files = [p for p in staged if p.suffix == ".json"]
        mdx_files = [p for p in staged if p.suffix == ".mdx"]
        readme_files = [p for p in staged if p.name == "README.md"]
        force = args.force

    if not json_files and not mdx_files and not readme_files:
        print("No EN source files to translate.")
        sys.exit(0)

    print(f"Files: {len(json_files)} JSON, {len(mdx_files)} MDX, {len(readme_files)} README  ×  {len(target_locales)} locale(s)")

    # Build task list: each (locale, file) pair is an independent task
    Task = tuple[str, str, Path]  # (type, locale, src_path)
    tasks: list[Task] = []
    for locale in target_locales:
        for src in json_files:
            tasks.append(("json", locale, src))
        if locale in UI_ONLY_LOCALES:
            continue
        for src in mdx_files:
            tasks.append(("mdx", locale, src))
        for src in readme_files:
            tasks.append(("readme", locale, src))

    output_files: list[Path] = []
    refused: KeyRefused | None = None

    with ThreadPoolExecutor(max_workers=50) as executor:  # high ceiling; actual limit is _api_semaphore
        future_map = {}
        for task_type, locale, src in tasks:
            if task_type == "json":
                f = executor.submit(translate_json_file, src, locale, config, force, args.batch_size)
            elif task_type == "mdx":
                f = executor.submit(translate_mdx_file, src, locale, config, force)
            else:
                f = executor.submit(translate_readme_file, src, locale, config, force)
            future_map[f] = (task_type, locale, src)

        for future in as_completed(future_map):
            task_type, locale, src = future_map[future]
            try:
                out = future.result()
                if out:
                    output_files.append(out)
            except KeyRefused as exc:
                refused = refused or exc
            except Exception as exc:
                tprint(f"  [{locale}] {src.name}: UNEXPECTED ERROR — {exc}")

    if refused is not None or _key_refused.is_set():
        # Files finished before the refusal are left on disk but not staged,
        # and the hash index is not written: the next run starts over.
        print(
            "ERROR: the LLM provider refused the API key, so nothing was translated.\n"
            f"  {refused or 'see the first refusal above'}\n"
            "  Check FAST_LLM_API_KEY / LLM_API_KEY and LLM_BASE_URL (locally: .env; "
            "in CI: the repository's Actions secrets).",
            file=sys.stderr,
        )
        sys.exit(1)

    # Git hook mode flag (must be set before first use)
    git_hook = os.environ.get("GIT_HOOK") == "1"

    # docs.json navigation is managed by scripts/build-docs-nav.py
    # (fed from docs/nav.template.json + scripts/docs-nav-glossary.json
    # + docs/nav-overrides/*.json). Nothing to do here.

    # Flush hash index to disk once at the end
    _flush_hashes()

    # Git hook mode: stage all output files AND the translation hash index.
    # Forgetting the hash index makes CI see stale entries, miss on any
    # newly-translated section, and re-invoke the LLM — which produces
    # slightly different (nondeterministic) output and triggers a redundant
    # `chore(i18n)` auto-commit from the i18n-sync workflow.
    if git_hook and output_files:
        to_stage = [str(p) for p in output_files]
        if _HASHES_PATH.exists():
            to_stage.append(str(_HASHES_PATH))
        try:
            subprocess.run(["git", "add", "--"] + to_stage, check=True, cwd=ROOT)
            print(f"Staged {len(output_files)} translated file(s) + hash index")
        except subprocess.CalledProcessError as exc:
            print(f"WARNING: git add failed: {exc}")
    elif output_files:
        print(f"\nDone. Wrote {len(output_files)} translated file(s).")


if __name__ == "__main__":
    main()
