"""Logging to journald (stdout) with bot tokens redacted from every record."""
from __future__ import annotations

import logging
import re
import sys

_TOKEN = re.compile(r"\b\d{5,15}:[A-Za-z0-9_-]{30,64}\b")
_BOT_URL = re.compile(r"/bot\d{5,15}:[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    return _BOT_URL.sub("/bot[REDACTED]", _TOKEN.sub("[REDACTED_TOKEN]", text))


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
