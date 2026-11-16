"""Writing the values a request was filled in with as ``***``.

The HTTP Request step fills its address, headers and body in from
variables, and the other side may answer with what it was sent (an error
page that quotes the request, an echo service). What the run keeps for
people to read (the step's error, the previews of each step) has those
values written ``***``. The step's output itself is not touched: it is the
workflow's data.
"""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Iterable
from urllib.parse import quote, quote_plus

from .limits import HTTP_MASKED_VALUE_MIN_CHARS

MASK = "***"
_PERCENT_ESCAPE = re.compile(r"%[0-9A-F]{2}")


def basic_credentials(username: str, password: str) -> str:
    """What ``Authorization: Basic`` carries for *username* and *password*."""
    return base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def _forms(value: str) -> set[str]:
    """*value* as it is, and as it stands in JSON, in a percent-encoded
    address (either case), in a form body and in HTML."""
    encoded = quote(value, safe="")
    return {
        value,
        json.dumps(value, ensure_ascii=False)[1:-1],
        json.dumps(value)[1:-1],
        encoded,
        _PERCENT_ESCAPE.sub(lambda escape: escape.group().lower(), encoded),
        quote_plus(value, safe=""),
        html.escape(value),
    }


def masked(text: str, values: Iterable[str]) -> str:
    """*text* with each of *values*, in each of its forms, written ``***``.

    A value shorter than :data:`HTTP_MASKED_VALUE_MIN_CHARS` is left alone:
    it would match ordinary text, and it is not a secret.
    """
    forms: set[str] = set()
    for value in values:
        if len(value) >= HTTP_MASKED_VALUE_MIN_CHARS:
            forms.update(_forms(value))
    # Longest first: a value that contains another is masked whole.
    for form in sorted(forms, key=len, reverse=True):
        if form:
            text = text.replace(form, MASK)
    return text
