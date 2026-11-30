"""Logging to journald (stdout) with bot tokens redacted from every record."""
from __future__ import annotations

import logging
import re
import sys

_TOKEN = re.compile(r"\b\d{5,15}:[A-Za-z0-9_-]{30,64}\b")
_BOT_URL = re.compile(r"/bot\d{5,15}:[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    text = _BOT_URL.sub("/bot[REDACTED]", _TOKEN.sub("[REDACTED_TOKEN]", text))
    # journalctl/systemd terminals routinely mis-render right-to-left and non-ASCII text (seen in
    # practice: a bot's own Persian display name, pulled in by aiogram's own "Run polling for
    # bot ... - '<name>'" log line, not something this code writes itself). Scrubbing non-ASCII
    # from every final log line -- after formatting, so it catches third-party log lines too, not
    # just ones this codebase writes -- keeps every log readable in a plain SSH terminal.
    return text.encode("ascii", "ignore").decode("ascii")


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("aiogram.event").setLevel(max(logging.getLevelName(level), logging.INFO))
