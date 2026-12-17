"""Storage name rules shared by the CLI converters and the repo layer."""

from __future__ import annotations

from txstore import is_unsafe_path


def is_safe_name(name: str) -> bool:
    """Report whether a relative storage subpath is safe to build a key from.

    A dist, component, `Sources` `Directory`, or package `Filename`: it may hold `/`
    (`updates/main`), but never a segment that steers the path out of its directory, nor a `.`
    segment, which would let two names alias one key, as `bookworm/./x` and `bookworm/x`
    -> [VALIDATION.md](VALIDATION.md#debian-source-strings),
    [VALIDATION.md](VALIDATION.md#filename-safety).

    Args:
        name: A POSIX-normalized relative subpath.

    Returns:
        True when the name is non-empty, holds no `.` segment, and passes the unsafe-key rule.
    """
    return bool(name) and "." not in name.split("/") and not is_unsafe_path(name)
