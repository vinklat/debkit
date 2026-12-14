"""Log line shapes several tests check, spelled once on the test side.

`tests/test_log_cap.py` owns the wording it builds; a site test checks only its own count and label.
"""

from __future__ import annotations


def not_logged(count: int, label: str) -> str:
    """The line `CappedLines` ends an overflowing walk with.

    Args:
        count: How many lines past the cap the walk counted.
        label: What the site names its lines.

    Returns:
        The counting line.
    """
    return f"{count} more {label} not logged."
