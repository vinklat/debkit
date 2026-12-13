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
CONTROL_ESCAPES = {
    code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != ord("\t")
}

# Unicode format and separator characters that reorder, hide, or break a terminal line: bidi
# marks, embeddings, overrides, and isolates, zero-width characters, the line and paragraph
# separators, the byte order mark, and interlinear annotation marks. Each becomes ``\uNNNN``.
FORMAT_ESCAPES = {
    code: f"\\u{code:04x}"
    for code in (
        0x061C,
        0x180E,
        *range(0x200B, 0x2010),
        *range(0x2028, 0x202F),
        *range(0x2060, 0x2065),
        *range(0x2066, 0x2070),
        0xFEFF,
        *range(0xFFF9, 0xFFFC),
    )
}

_ESCAPES = CONTROL_ESCAPES | FORMAT_ESCAPES

# a traceback spans lines by design, so it keeps its newlines
_TRACEBACK_ESCAPES = {code: text for code, text in _ESCAPES.items() if code != ord("\n")}

# longest untrusted token a message quotes whole
BRIEF_MAX = 80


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


def escape_control(text: str) -> str:
    r"""Replace each control and format character in `text` with a visible escape.

    Args:
        text: Untrusted text.

    Returns:
        The text with each C0/C1 control but tab as ``\xNN`` and each `FORMAT_ESCAPES` character as
        ``\uNNNN``, safe to write to a terminal on one line.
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
