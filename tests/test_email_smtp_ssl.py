"""SMTP transport-mode resolution: an unrecognized SMTP_SSL must fail closed.

Covers both SMTP call sites — the system-email path (`web.email`) and the
email channel (`core.channels.email`) — since both
authenticate with `server.login()` and would leak credentials in cleartext if a
typo in SMTP_SSL silently selected the unencrypted transport.
"""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from fim_one.core.channels.email import EmailChannel
from fim_one.core.channels.smtp import resolve_ssl_mode
from fim_one.core.tool.builtin.email_send import EmailSendTool
from fim_one.web.email import _send_email


@pytest.fixture(autouse=True)
def smtp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USER", "bot@example.com")
    monkeypatch.setenv("SMTP_PASS", "hunter2")


class TestResolveSslMode:
    def test_defaults_to_ssl_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SMTP_SSL", raising=False)
        assert resolve_ssl_mode() == "ssl"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("ssl", "ssl"),
            ("SSL", "ssl"),
            ("tls", "tls"),
            (" tls ", "tls"),
            ("none", "none"),
            ("", "none"),
        ],
    )
    def test_accepts_known_modes(
        self, monkeypatch: pytest.MonkeyPatch, raw: str, expected: str
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", raw)
        assert resolve_ssl_mode() == expected

    @pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "starttls", "sslv3"])
    def test_rejects_unknown_mode_instead_of_downgrading(
        self, monkeypatch: pytest.MonkeyPatch, raw: str
    ) -> None:
        """A typo must raise, not silently drop to the cleartext-login path."""
        monkeypatch.setenv("SMTP_SSL", raw)
        with pytest.raises(ValueError, match="SMTP_SSL must be one of"):
            resolve_ssl_mode()


class TestSystemEmailTransport:
    def test_typo_never_opens_a_plaintext_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", "true")
        with patch("smtplib.SMTP") as plain, patch("smtplib.SMTP_SSL") as secure:
            with pytest.raises(ValueError):
                _send_email("user@example.com", "hi", "<p>hi</p>")
        plain.assert_not_called()
        secure.assert_not_called()

    def test_explicit_none_still_sends_but_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", "none")
        with patch("smtplib.SMTP") as plain:
            plain.return_value.__enter__.return_value = MagicMock()
            with caplog.at_level(logging.WARNING, logger="fim_one.core.channels.smtp"):
                _send_email("user@example.com", "hi", "<p>hi</p>")
        plain.assert_called_once()
        assert "cleartext" in caplog.text

    def test_default_uses_smtp_over_ssl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SMTP_SSL", raising=False)
        with patch("smtplib.SMTP_SSL") as secure, patch("smtplib.SMTP") as plain:
            secure.return_value.__enter__.return_value = MagicMock()
            _send_email("user@example.com", "hi", "<p>hi</p>")
        secure.assert_called_once()
        plain.assert_not_called()


class TestEmailChannelTransport:
    """The email channel shares the same login()-over-SMTP hazard."""

    def test_typo_never_opens_a_plaintext_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", "true")
        with patch("smtplib.SMTP") as plain, patch("smtplib.SMTP_SSL") as secure:
            with pytest.raises(ValueError):
                EmailChannel._send_sync(
                    to="user@example.com", subject="hi", body="<p>hi</p>"
                )
        plain.assert_not_called()
        secure.assert_not_called()

    def test_explicit_none_still_sends_but_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", "none")
        with patch("smtplib.SMTP") as plain:
            plain.return_value.__enter__.return_value = MagicMock()
            with caplog.at_level(logging.WARNING, logger="fim_one.core.channels.smtp"):
                EmailChannel._send_sync(
                    to="user@example.com", subject="hi", body="<p>hi</p>"
                )
        plain.assert_called_once()
        assert "cleartext" in caplog.text


class TestEmailSendToolTransport:
    """EmailSendTool._send must share the same fail-closed SMTP_SSL rules."""

    def test_typo_never_opens_a_plaintext_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_SSL", "true")
        with patch("smtplib.SMTP") as plain, patch("smtplib.SMTP_SSL") as secure:
            result = EmailSendTool()._send("user@example.com", "hi", "body", False, "", "")
        assert result.startswith("[Error] ValueError:")
        assert "SMTP_SSL must be one of" in result
        plain.assert_not_called()
        secure.assert_not_called()

    def test_whitespace_padded_ssl_uses_encrypted_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", " ssl ")
        with patch("smtplib.SMTP_SSL") as secure, patch("smtplib.SMTP") as plain:
            secure.return_value.__enter__.return_value = MagicMock()
            result = EmailSendTool()._send("user@example.com", "hi", "body", False, "", "")
        assert result == "Email sent to user@example.com."
        secure.assert_called_once()
        plain.assert_not_called()

    def test_whitespace_padded_tls_uses_starttls(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SMTP_SSL", " tls ")
        with patch("smtplib.SMTP") as plain, patch("smtplib.SMTP_SSL") as secure:
            server = MagicMock()
            plain.return_value.__enter__.return_value = server
            result = EmailSendTool()._send("user@example.com", "hi", "body", False, "", "")
        assert result == "Email sent to user@example.com."
        plain.assert_called_once()
        server.starttls.assert_called_once()
        secure.assert_not_called()

    def test_explicit_none_still_sends_but_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("SMTP_SSL", "none")
        with patch("smtplib.SMTP") as plain:
            plain.return_value.__enter__.return_value = MagicMock()
            with caplog.at_level(logging.WARNING, logger="fim_one.core.channels.smtp"):
                result = EmailSendTool()._send("user@example.com", "hi", "body", False, "", "")
        assert result == "Email sent to user@example.com."
        plain.assert_called_once()
        assert "cleartext" in caplog.text
