"""Coverage for `debkit._escape.quote_brief` → [STYLE.md](../STYLE.md#logging)."""

from __future__ import annotations

import pytest

from debkit._escape import BRIEF_MAX, quote_brief


@pytest.mark.parametrize(
    ("token", "quoted"),
    [
        ("x" * BRIEF_MAX, repr("x" * BRIEF_MAX)),
        ("x" * (BRIEF_MAX + 1), repr("x" * BRIEF_MAX) + "...(+1 chars)"),
        ("a\nb", "'a\\nb'"),
        (None, "None"),
    ],
    ids=["at-the-limit", "past-the-limit", "control-character", "missing-field"],
)
def test_quote_brief_keeps_a_token_to_the_limit_and_counts_the_cut(
    token: str | None, quoted: str
) -> None:
    """The cut count follows the closing quote, so it never reads as part of the token."""
    assert quote_brief(token) == quoted
