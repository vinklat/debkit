"""Coverage for `debkit.repo.log_cap.CappedLines` → [STYLE.md](../STYLE.md#logging)."""

from __future__ import annotations

import logging

import pytest

from debkit.repo.log_cap import LINES_MAX, CappedLines

_LOGGER = logging.getLogger("debkit.test_log_cap")


@pytest.mark.parametrize(
    ("added", "messages"),
    [
        (0, []),
        (LINES_MAX, [f"line {i}" for i in range(LINES_MAX)]),
        (
            LINES_MAX + 1,
            [*(f"line {i}" for i in range(LINES_MAX)), "1 more test lines not logged."],
        ),
    ],
    ids=["none", "at-the-cap", "one-past-the-cap"],
)
def test_capped_lines_log_to_the_cap_then_count_the_rest(
    added: int, messages: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING), CappedLines(_LOGGER, logging.WARNING, "test lines") as w:
        for i in range(added):
            w.add("line %d", i)

    assert caplog.messages == messages


def test_capped_lines_name_the_walking_function(caplog: pytest.LogCaptureFixture) -> None:
    """Every line, the count line too, names the caller, not `CappedLines`."""
    with caplog.at_level(logging.WARNING), CappedLines(_LOGGER, logging.WARNING, "x") as w:
        for _ in range(LINES_MAX + 1):
            w.add("line")

    assert len(caplog.records) == LINES_MAX + 1
    assert {r.funcName for r in caplog.records} == {"test_capped_lines_name_the_walking_function"}
