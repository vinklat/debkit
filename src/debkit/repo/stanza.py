"""Control-file fields: names compared without case, and single paragraphs read.

Debian Policy 5.1 field names ignore case, as apt and dpkg read them
-> [VALIDATION.md](VALIDATION.md#field-names).
"""

from __future__ import annotations

import string
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from email.message import Message
from email.parser import Parser
from typing import NamedTuple

# Only ASCII letters fold, as apt's `strncasecmp` compares names: `str.lower()` also maps the
# Kelvin sign U+212A to `k`, so a name apt keeps apart would match a policy name
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

# name as written -> (shared spelling, folded name): a mirror repeats a few names in every
# stanza, so each FieldMap stores the shared strings instead of new copies per package. Only
# stored names enter it, never a long one (Debian's longest is about 24 characters), and it is
# cleared when full, so names from a hostile index cannot grow it in count or in bytes
_NAMES: dict[str, tuple[str, str]] = {}
_NAMES_MAX = 4096
_SHARED_NAME_MAX = 64


def fold_name(name: str) -> str:
    """Fold a field name for a comparison without case.

    Only ASCII letters fold, as apt compares names; any other character matches only itself.

    Args:
        name: The field name as written.

    Returns:
        The name to compare.
    """
    # on an ASCII name `lower()` folds exactly the ASCII letters, and faster than `translate`
    return name.lower() if name.isascii() else name.translate(_ASCII_LOWER)


def _shared_name(name: str) -> tuple[str, str]:
    """Return the spelling of a field name to store, shared across stanzas, and its folded form.

    Args:
        name: The field name as written.

    Returns:
        An equal spelling, shared unless the name is long, and the name to compare.
    """
    if len(name) > _SHARED_NAME_MAX:
        return name, fold_name(name)
    shared = _NAMES.get(name)
    if shared is None:
        if len(_NAMES) >= _NAMES_MAX:
            _NAMES.clear()
        shared = _NAMES[name] = (name, fold_name(name))
    return shared


class FieldMap(MutableMapping[str, str]):
    """Control-file fields keyed by name without case.

    The first spelling of a name is kept and a later value replaces its value, as
    `debian.deb822` merges them, so a name never appears twice in different cases. Equality,
    inherited from `Mapping`, compares the kept spellings as written, so a stanza that only
    renames a field's case counts as changed.
    """

    def __init__(self, fields: Mapping[str, str] | Iterable[tuple[str, str]] = ()) -> None:
        """Initialize from a mapping or from pairs; a later pair wins.

        Args:
            fields: The initial fields.
        """
        # folded name -> first spelling, and first spelling -> value; no per-field tuple
        self._names: dict[str, str] = {}
        self._values: dict[str, str] = {}
        self.update(fields)

    def __getitem__(self, name: str) -> str:
        """Return the value of a field.

        Args:
            name: The field name, any case.

        Returns:
            The field value.
        """
        return self._values[self._names[fold_name(name)]]

    def __setitem__(self, name: str, value: str) -> None:
        """Set a field value, keeping the first spelling of its name.

        Args:
            name: The field name, any case.
            value: The new value.
        """
        spelling, key = _shared_name(name)
        self._values[self._names.setdefault(key, spelling)] = value

    def __delitem__(self, name: str) -> None:
        """Delete a field.

        Args:
            name: The field name, any case.
        """
        del self._values[self._names.pop(fold_name(name))]

    def __contains__(self, name: object) -> bool:
        """Report whether a field is present.

        Args:
            name: The field name, any case.

        Returns:
            True when the field is present.
        """
        return isinstance(name, str) and fold_name(name) in self._names

    def __iter__(self) -> Iterator[str]:
        """Iterate the first spelling of each name, in insertion order.

        Returns:
            An iterator over the field names.
        """
        return iter(self._values)

    def __len__(self) -> int:
        """Return the number of fields.

        Returns:
            The number of fields.
        """
        return len(self._values)

    def __repr__(self) -> str:
        """Return a representation of the fields.

        Returns:
            The fields as a dict representation.
        """
        return f"FieldMap({dict(self)!r})"


def repeated_names(names: Iterable[str]) -> list[str]:
    """List the names that appear more than once, compared without case.

    Args:
        names: The field names in file order.

    Returns:
        The folded repeated names, sorted.
    """
    counts = Counter(fold_name(name) for name in names)
    return sorted(name for name, count in counts.items() if count > 1)


class Stanza(NamedTuple):
    """The first paragraph of a control file, parsed.

    Attributes:
        message: The fields of the first paragraph, in file order, repeats kept.
        more_paragraphs: A field follows an empty line: the file held more than one
            paragraph, which a single-paragraph file must not.
        unreadable: A line of the first paragraph is neither a field, a continuation, nor
            empty, so the email parser stopped there and every field after it is missing.
    """

    message: Message
    more_paragraphs: bool
    unreadable: bool


def parse_stanza(text: str) -> Stanza:
    """Parse the first paragraph of a `.changes`, a `Release`, or one `Sources` stanza.

    Debian Policy 5.1 ends a paragraph at an empty line. CRLF line ends are read as LF and
    leading empty lines are skipped; what a later paragraph or an unreadable line means is
    the caller's rule -> [VALIDATION.md](VALIDATION.md#blank-lines). A line of only spaces
    or tabs is not empty: it continues the field before it, as apt reads it.

    Args:
        text: The decoded file.

    Returns:
        The first paragraph's fields, whether more paragraphs follow, and whether a line
        hid the fields after it.
    """
    lines = text.replace("\r\n", "\n").lstrip("\n").split("\n")
    end = lines.index("") if "" in lines else len(lines)
    message = Parser().parsestr("".join(f"{line}\n" for line in lines[:end]))
    # every line went to the parser as a header; one it cannot read as a field or a
    # continuation ends the headers there and leaves the rest as a payload
    unreadable = bool(message.get_payload()) or bool(message.defects)
    return Stanza(message, any(lines[end:]), unreadable)
