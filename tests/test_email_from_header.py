"""SMTP From header formatting for non-ASCII and special-character display names."""
from __future__ import annotations

import email
import os
from collections.abc import Callable
from email import policy
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from fim_one.core.channels.email import EmailChannel
from fim_one.core.tool.builtin.email_send import EmailSendTool
from fim_one.web.email import _send_email

_SMTP = {
    "SMTP_HOST": "smtp.acme.cn",
    "SMTP_USER": "noreply@acme.cn",
    "SMTP_PASS": "x",
    "SMTP_SSL": "ssl",
}
_SENDERS: dict[str, Callable[[], Any]] = {
    "login codes": lambda: _send_email("a@x.com", "s", "b"),
    "email channel": lambda: EmailChannel._send_sync(to="a@x.com", subject="s", body="b"),
    "email_send": lambda: EmailSendTool()._send("a@x.com", "s", "b", False, "", ""),
}


def _sent(send: Callable[[], Any], **env: str) -> Any:
    server = MagicMock()
    with patch.dict(os.environ, {**_SMTP, **env}), patch("smtplib.SMTP_SSL") as smtp:
        smtp.return_value.__enter__.return_value = server
        send()
    _, _, text = server.sendmail.call_args.args
    return email.message_from_string(text, policy=policy.default)


@pytest.mark.parametrize("sender", list(_SENDERS))
@pytest.mark.parametrize("name", ["飞目科技", "Acme, Inc.", "Acme", ""])
def test_from_header_preserves_display_name_and_address(sender: str, name: str) -> None:
    message = _sent(_SENDERS[sender], SMTP_FROM_NAME=name)
    (address,) = message["From"].addresses
    assert (address.display_name, address.addr_spec) == (name, "noreply@acme.cn")
