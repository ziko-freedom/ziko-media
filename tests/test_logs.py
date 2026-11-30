"""Log redaction: tokens stripped, every line kept pure ASCII for SSH terminals."""
from __future__ import annotations

from zikomedia.logs import redact


def test_bot_tokens_are_redacted() -> None:
    text = "something with a token 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1 leaked"
    out = redact(text)
    assert "[REDACTED_TOKEN]" in out and "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1" not in out


def test_bot_api_urls_are_redacted() -> None:
    text = "GET /bot123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1/getMe"
    out = redact(text)
    assert "/bot[REDACTED]" in out and "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1" not in out


def test_non_ascii_text_is_stripped() -> None:
    """A bot's own Persian display name, pulled in by a third-party library's own log line (not
    something this codebase writes), must still come out pure ASCII -- right-to-left and
    non-ASCII text break plain SSH terminal rendering."""
    text = "Run polling for bot @my_bot id=123 - 'مدیا'"
    out = redact(text)
    assert out.isascii()
    assert "Run polling for bot @my_bot id=123" in out


def test_plain_ascii_text_is_unchanged() -> None:
    text = "INFO zikomedia.main: starting up, nothing special here"
    assert redact(text) == text
