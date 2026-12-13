"""Coverage for `debkit.repo.log_cap.CappedLines` → [STYLE.md](../STYLE.md#logging)."""

from __future__ import annotations

import logging

import pytest

from debkit.repo.log_cap import LINES_MAX, CappedLines, named_first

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
    with caplog.at_level(logging.WARNING), CappedLines(_LOGGER, "test lines") as w:
        for i in range(added):
            w.add("line %d", i)

    assert caplog.messages == messages


def test_capped_lines_name_the_walking_function(caplog: pytest.LogCaptureFixture) -> None:
    """Every line, the count line too, names the caller, not `CappedLines`."""
    with caplog.at_level(logging.WARNING), CappedLines(_LOGGER, "x") as w:
        for _ in range(LINES_MAX + 1):
            w.add("line")

    assert len(caplog.records) == LINES_MAX + 1
    assert {r.funcName for r in caplog.records} == {"test_capped_lines_name_the_walking_function"}


def _failing_walk(lines: int) -> None:
    with CappedLines(_LOGGER, "test lines") as w:
        for i in range(lines):
            w.add("line %d", i)
        raise RuntimeError


def test_capped_lines_count_what_a_failing_walk_did_not_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The lines logged before the failure were real, so their count is kept."""
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        _failing_walk(LINES_MAX + 2)

    assert caplog.messages[-1] == "2 more test lines not logged."


def test_capped_lines_add_no_count_to_a_failing_walk_within_the_cap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A walk failing before the cap logged every line, so it counts nothing."""
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        _failing_walk(LINES_MAX)

    assert caplog.messages == [f"line {i}" for i in range(LINES_MAX)]


def test_capped_lines_skip_a_reported_key_across_walks(caplog: pytest.LogCaptureFixture) -> None:
    """A key an earlier walk sharing `reported` logged or counted is neither logged nor counted."""
    reported: set[object] = set()
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            with CappedLines(_LOGGER, "test lines", reported) as w:
                for i in range(LINES_MAX + 1):
                    w.add("line %d", i, key=i)

    assert caplog.messages == [f"line {i}" for i in range(LINES_MAX)] + [
        "1 more test lines not logged."
    ]


@pytest.mark.parametrize(
    ("count", "shown"),
    [
        (0, ""),
        (LINES_MAX, ", ".join(f"'n{i}'" for i in range(LINES_MAX))),
        (LINES_MAX + 2, ", ".join(f"'n{i}'" for i in range(LINES_MAX)) + ", and 2 more"),
    ],
    ids=["none", "at-the-cap", "past-the-cap"],
)
def test_named_first_quotes_the_first_names_and_counts_the_rest(count: int, shown: str) -> None:
    assert named_first([f"n{i}" for i in range(count)]) == shown
