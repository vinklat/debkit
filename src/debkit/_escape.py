"""Control-character escaping and quoting for untrusted text bound for a terminal.

Repository content (Release fields, storage keys) could carry an ANSI escape that rewrites the
terminal, a newline that forges a line (CWE-117), or a bidi override that reorders it; log lines
and brief output escape it the same way → [CONFIG.md](CONFIG.md#output-flag). A remote token can
also be megabytes long, so a message quotes it through `quote_brief`, and the log handler cuts a
whole message through `cut_text`; both count the cut as ``...(+N chars)`` →
[STYLE.md](STYLE.md#logging). A leaf: it imports no `debkit` module.
"""

from __future__ import annotations

# C0 and C1 control characters and DEL, except tab, each become a visible ``\xNN``.
_CONTROL_ESCAPES = {
    code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != ord("\t")
}

# Unicode format (Cf) and line and paragraph separator (Zl, Zp) characters, which reorder, hide, or
# break a terminal line: bidi marks and overrides, zero-width characters, the byte order mark, tag
# characters, and the rest of Cf as of Unicode 15.1 to 17.0. Each becomes ``\uNNNN``, or
# ``\UNNNNNNNN`` above U+FFFF so a following digit never reads as part of the code.
_FORMAT_ESCAPES = {
    code: f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"
    for code in (
        0x00AD,
        *range(0x0600, 0x0606),
        0x061C,
        0x06DD,
        0x070F,
        *range(0x0890, 0x0892),
        0x08E2,
        0x180E,
        *range(0x200B, 0x2010),
        *range(0x2028, 0x202F),
        *range(0x2060, 0x2065),
        # U+2065 is unassigned (Cn), so not a format character
        *range(0x2066, 0x2070),
        0xFEFF,
        *range(0xFFF9, 0xFFFC),
        0x110BD,
        0x110CD,
        *range(0x13430, 0x13440),
        *range(0x1BCA0, 0x1BCA4),
        *range(0x1D173, 0x1D17B),
        0xE0001,
        *range(0xE0020, 0xE0080),
    )
}

# Lone surrogates (Cs), as a filename of undecodable bytes carries them on POSIX; a strict
# UTF-8 stream refuses to encode one, so each becomes ``\uNNNN``.
_SURROGATE_ESCAPES = {code: f"\\u{code:04x}" for code in range(0xD800, 0xE000)}

_ESCAPES = _CONTROL_ESCAPES | _FORMAT_ESCAPES | _SURROGATE_ESCAPES

# a traceback spans lines by design, so it keeps its newlines
_TRACEBACK_ESCAPES = {code: text for code, text in _ESCAPES.items() if code != ord("\n")}

# longest untrusted token a message quotes whole
BRIEF_MAX = 80

# longest caught error message a per-item log line shows whole; a storage error names its key,
# yet a short one still reads with its cause
ERROR_MAX = 256


def _cut_mark(extra: int) -> str:
    """Name how many characters a cut dropped, as every cut in a message spells it.

    Args:
        extra: The number of characters dropped.

    Returns:
        ``...(+N chars)``.
    """
    return f"...(+{extra} chars)"


def quote_brief(text: str | None) -> str:
    """Quote an untrusted token for a log line or an exception message.

    The token is cut before its `repr`, so the cut never splits an escape.

    Args:
        text: A token read from a remote or stored file, such as a Release field; None for a
            field that is missing.

    Returns:
        The token's `repr`, cut to its first `BRIEF_MAX` characters with the cut count after the
        closing quote, so the count never reads as part of the token; ``None`` for None.
    """
    if text is None or len(text) <= BRIEF_MAX:
        return repr(text)
    return f"{text[:BRIEF_MAX]!r}{_cut_mark(len(text) - BRIEF_MAX)}"


def cut_text(text: str, limit: int) -> str:
    """Cut `text` to its first `limit` characters, counting the rest after it.

    Args:
        text: A log message, cut before it is escaped so the cut never splits an escape.
        limit: The most characters kept.

    Returns:
        The text unchanged when it fits; otherwise its start followed by ``...(+N chars)``.
    """
    if len(text) <= limit:
        return text
    return f"{text[:limit]}{_cut_mark(len(text) - limit)}"


def brief_error(exc: BaseException) -> str:
    """Show a caught error in a per-item log line that already quotes its item.

    Args:
        exc: An error whose message may embed the whole untrusted key, as a storage error does.

    Returns:
        The error's message, cut to its first `ERROR_MAX` characters.
    """
    return cut_text(str(exc), ERROR_MAX)


def escape_control(text: str) -> str:
    r"""Replace each control and format character in `text` with a visible escape.

    Args:
        text: Untrusted text.

    Returns:
        The text with each C0/C1 control but tab as ``\xNN``, each `_FORMAT_ESCAPES` character as
        ``\uNNNN`` or ``\UNNNNNNNN``, and each lone surrogate as ``\uNNNN``, safe to write to a
        terminal on one line and to encode as UTF-8.
    """
    return text.translate(_ESCAPES)


def escape_traceback(text: str) -> str:
    """Escape a traceback as `escape_control` does, keeping its newlines.

    Args:
        text: A formatted traceback or stack, whose exception message may carry untrusted text.

    Returns:
        The traceback, still one line per frame.
    """
    return text.translate(_TRACEBACK_ESCAPES)
