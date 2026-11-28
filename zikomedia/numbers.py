"""Safe integer parsing from user input.

``str.isdigit()`` is true for Unicode digits that ``int()`` cannot parse (for example the
superscript "\u00b2"), which would raise ``ValueError`` right after a check that said it was
safe. These helpers require plain ASCII digits, which is what every caller here actually needs.
"""
from __future__ import annotations


def is_uint(text: str) -> bool:
    """True for one or more ASCII digits (a non-negative integer, as text)."""
    return text.isascii() and text.isdigit()


def is_int(text: str) -> bool:
    """Like :func:`is_uint`, also allowing one leading ``-`` (a possibly negative integer)."""
    return is_uint(text.removeprefix("-")) if text.startswith("-") else is_uint(text)


def parse_uint(text: str, default: int | None = None) -> int | None:
    return int(text) if is_uint(text) else default


def parse_int(text: str, default: int | None = None) -> int | None:
    return int(text) if is_int(text) else default
