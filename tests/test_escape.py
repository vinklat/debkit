"""Coverage for `debkit._escape` quoting and cutting → [STYLE.md](../STYLE.md#logging)."""

from __future__ import annotations

import sys
import unicodedata

import pytest

from debkit._escape import (
    _FORMAT_ESCAPES,
    BRIEF_MAX,
    ERROR_MAX,
    brief_error,
    cut_text,
    escape_control,
    escape_traceback,
    quote_brief,
)


@pytest.mark.parametrize(
    ("token", "quoted"),
    [
        ("x" * BRIEF_MAX, repr("x" * BRIEF_MAX)),
        ("x" * (BRIEF_MAX + 1), repr("x" * BRIEF_MAX) + "...(+1 chars)"),
        ("a\nb", "'a\\nb'"),
        ("x" * (BRIEF_MAX - 1) + "\ny", "'" + "x" * (BRIEF_MAX - 1) + "\\n'...(+1 chars)"),
        ("x" * BRIEF_MAX + "\ny", "'" + "x" * BRIEF_MAX + "'...(+2 chars)"),
        ("x" * (BRIEF_MAX - 1) + "'y", '"' + "x" * (BRIEF_MAX - 1) + "'\"...(+1 chars)"),
        (
            "x" * (BRIEF_MAX - 1) + "\U000e0041y",
            "'" + "x" * (BRIEF_MAX - 1) + "\\U000e0041'...(+1 chars)",
        ),
        (None, "None"),
    ],
    ids=[
        "at-the-limit",
        "past-the-limit",
        "control-character",
        "escape-at-the-last-kept-index",
        "escape-at-the-first-cut-index",
        "quote-at-the-last-kept-index",
        "widest-escape-at-the-last-kept-index",
        "missing-field",
    ],
)
def test_quote_brief_keeps_a_token_to_the_limit_and_counts_the_cut(
    token: str | None, quoted: str
) -> None:
    """The cut count follows the closing quote, so it never reads as part of the token."""
    assert quote_brief(token) == quoted


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        ("x" * 5, "x" * 5),
        ("x" * 6, "x" * 5 + "...(+1 chars)"),
        ("", ""),
    ],
    ids=["at-the-limit", "one-past-the-limit", "empty"],
)
def test_cut_text_keeps_text_to_the_limit_and_counts_the_cut(text: str, cut: str) -> None:
    assert cut_text(text, 5) == cut


def test_brief_error_keeps_a_message_to_the_limit_and_counts_the_cut() -> None:
    assert brief_error(OSError("x" * ERROR_MAX)) == "x" * ERROR_MAX
    assert brief_error(OSError("x" * (ERROR_MAX + 1))) == "x" * ERROR_MAX + "...(+1 chars)"


@pytest.mark.parametrize(
    ("char", "shown"),
    [
        ("\u202e", "\\u202e"),
        ("\u2066", "\\u2066"),
        ("\u2028", "\\u2028"),
        ("\u200b", "\\u200b"),
        ("\ufeff", "\\ufeff"),
        ("\xad", "\\u00ad"),
        ("\U000e0041", "\\U000e0041"),
        ("\x9b", "\\x9b"),
        ("\n", "\\x0a"),
        ("\t", "\t"),
        ("é", "é"),
    ],
    ids=[
        "rlo",
        "lri",
        "line-sep",
        "zero-width",
        "bom",
        "soft-hyphen",
        "tag",
        "csi",
        "newline",
        "tab",
        "letter",
    ],
)
def test_escape_control_shows_control_and_format_characters(char: str, shown: str) -> None:
    assert escape_control(f"a{char}b") == f"a{shown}b"


def test_format_escapes_cover_every_format_and_separator_character() -> None:
    """A Python whose Unicode adds or retires a format character fails here until the table
    lists exactly them."""
    listed = {
        code
        for code in range(sys.maxunicode + 1)
        if unicodedata.category(chr(code)) in {"Cf", "Zl", "Zp"}
    }
    assert listed == _FORMAT_ESCAPES.keys(), f"Unicode {unicodedata.unidata_version}"


@pytest.mark.parametrize(
    "code", [0xD800, 0xDCFF, 0xDFFF], ids=["first", "surrogateescape-byte", "last"]
)
def test_escape_control_shows_a_lone_surrogate(code: int) -> None:
    """A strict UTF-8 stream would refuse the surrogate an undecodable filename carries."""
    shown = escape_control(f"a{chr(code)}b")

    assert shown == f"a\\u{code:04x}b"
    assert shown.isascii()


def test_escape_traceback_keeps_newlines_only() -> None:
    assert escape_traceback("line\x1b[2J\u202e\nnext\r") == "line\\x1b[2J\\u202e\nnext\\x0d"
