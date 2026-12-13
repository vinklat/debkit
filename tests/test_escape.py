"""Coverage for `debkit._escape` quoting and cutting → [STYLE.md](../STYLE.md#logging)."""

from __future__ import annotations

import pytest

from debkit._escape import BRIEF_MAX, cut_text, quote_brief


@pytest.mark.parametrize(
    ("token", "quoted"),
    [
        ("x" * BRIEF_MAX, repr("x" * BRIEF_MAX)),
        ("x" * (BRIEF_MAX + 1), repr("x" * BRIEF_MAX) + "...(+1 chars)"),
        ("a\nb", "'a\\nb'"),
        ("x" * (BRIEF_MAX - 1) + "\ny", "'" + "x" * (BRIEF_MAX - 1) + "\\n'...(+1 chars)"),
        ("x" * BRIEF_MAX + "\ny", "'" + "x" * BRIEF_MAX + "'...(+2 chars)"),
        ("x" * (BRIEF_MAX - 1) + "'y", '"' + "x" * (BRIEF_MAX - 1) + "'\"...(+1 chars)"),
        (None, "None"),
    ],
    ids=[
        "at-the-limit",
        "past-the-limit",
        "control-character",
        "escape-at-the-last-kept-index",
        "escape-at-the-first-cut-index",
        "quote-at-the-last-kept-index",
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
