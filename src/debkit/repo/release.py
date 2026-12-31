"""Class containing Debian Release file data."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple

from debian.deb822 import Deb822
from txstore import SUPPORT_HASH_LIST, StorageNotFoundException, calc_digests

from debkit._escape import brief_error, quote_brief
from debkit.repo.compress import SizeLimitError, read_capped
from debkit.repo.gnupg import PartlyVerifiedTextError, canonical_text, cleartext_body
from debkit.repo.hashes import (
    ChecksumException,
    HexDigests,
    parse_hash_block,
)
from debkit.repo.index_selection import (
    MAX_COMPONENT_SEGMENTS,
    cut_to_component_depth,
    ends_in_index_dir,
    parse_listed_index,
)
from debkit.repo.params import (
    ARCH_ANY,
    BINARY_INDEX_NAME,
    FLAT_COMPONENT,
    SOURCE_ARCH,
    is_safe_name,
    is_valid_arch,
)
from debkit.repo.probe import Probe
from debkit.repo.stanza import FieldMap, fold_name, parse_stanza

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from txstore import Storage

    from debkit.repo.gnupg import GnuPG
    from debkit.repo.params import RepoParams


logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Fields whose bare unindented continuation tokens are folded onto the previous line; why hash
# blocks are excluded -> `Release._fix_unindented_continuations`; names compared without case,
# as the parse reads them -> [VALIDATION.md](VALIDATION.md#field-names)
_CONTINUATION_FIELDS = frozenset(fold_name(name) for name in ("Architectures", "Components"))

# Largest Release file read when no signed Release records its size; it is read before its
# signature is checked -> [VALIDATION.md](VALIDATION.md#object-sizes)
MAX_RELEASE_BYTES = 16 * 1024 * 1024

# Every root Release file a load fetches and records digests for; no index stanza may vouch
# for one -> [CRYPTO.md](CRYPTO.md#verification-order)
ROOT_RELEASE_KEYS = frozenset({"Release", "InRelease", "Release.gpg"})

# gpg creating no signature most often means the passphrase is wrong
_GPG_ERR_MSG = "GnuPG sign error (maybe wrong passphrase?)"

# names compared without case, as the parse reads them -> [VALIDATION.md](VALIDATION.md#field-names)
_HASH_BLOCK_FIELDS = frozenset(fold_name(name) for name in SUPPORT_HASH_LIST)

# Fields a load logs: what identifies the Release, dates its freshness, and declares its selection.
# Hash blocks are parsed out first; a Release may hold any number of other fields, so a line
# naming each would grow with them -> [STYLE.md](STYLE.md#logging)
_LOGGED_FIELDS = (
    "Origin",
    "Label",
    "Suite",
    "Codename",
    "Version",
    "Date",
    "Valid-Until",
    "Components",
    "Architectures",
    "Component",
    "Architecture",
)


def _brief_fields(fields: Mapping[str, str]) -> str:
    """Render the identifying fields of a Release for a log line.

    Args:
        fields: Parsed Release fields.

    Returns:
        Each present `_LOGGED_FIELDS` field as `Name='value'`, each value through `quote_brief`.
    """
    return " ".join(
        f"{name}={quote_brief(fields[name])}" for name in _LOGGED_FIELDS if name in fields
    )


class SignatureMode(Enum):
    """How a root Release treats its signatures -> [CRYPTO.md](CRYPTO.md#gpg).

    Attributes:
        VERIFY_AND_SIGN: GPG verification on with a `GnuPG`: a load checks every
            signature present and a save signs.
        READ_SIGNED_UNVERIFIED: GPG verification on without a `GnuPG`, as the `sync`
            target: a load reads the signed form unverified and a save is refused.
        OFF: GPG verification off: a load reads either form unverified and a save writes
            unsigned, removing the stale signatures.
    """

    VERIFY_AND_SIGN = "verify-and-sign"
    READ_SIGNED_UNVERIFIED = "read-signed-unverified"
    OFF = "off"


class IndexEntry(NamedTuple):
    """One file listed in the digest block of a Release file.

    Attributes:
        key: Path as the Release lists it, relative to the layout prefix.
        path: Full storage path of the same object.
        digests: Digests and `Size` the Release records for it.
    """

    key: str
    path: str
    digests: dict[str, str]


class DropReason(Enum):
    """Why a Release token reader refused a token, worded as the line `Repo` logs ends."""

    UNSAFE_NAME = "is not a safe name"
    INDEX_DIR = "names an index directory"
    TOO_DEEP = f"is deeper than {MAX_COMPONENT_SEGMENTS} segments"
    NOT_ARCH = "is not an architecture"


class DroppedToken(NamedTuple):
    """A Release token the reader refused, with why, for the caller to log.

    Attributes:
        token: The token as the Release spells it.
        reason: Why it was dropped.
    """

    token: str
    reason: DropReason


class ReleaseTokens(NamedTuple):
    """The tokens of one root Release selection field.

    Attributes:
        field: The field read; None when no field was read, as for listed index paths.
        kept: The safe tokens, in Release order.
        dropped: The refused tokens, in Release order.
    """

    field: str | None
    kept: list[str]
    dropped: list[DroppedToken]


def _arch_tokens(names: Iterable[str]) -> tuple[list[str], list[DroppedToken]]:
    """Split architecture names by the token rule, skipping `all`.

    Every reader of a Release architecture, its field or its listed index paths, applies the same
    rule -> [VALIDATION.md](VALIDATION.md#architectures).

    Args:
        names: Architecture names, in the order read.

    Returns:
        The well-formed names and the dropped ones, each in the order read.
    """
    kept: list[str] = []
    dropped: list[DroppedToken] = []
    for name in names:
        if name == ARCH_ANY:
            continue
        if is_valid_arch(name):
            kept.append(name)
        else:
            dropped.append(DroppedToken(name, DropReason.NOT_ARCH))
    return kept, dropped


class ReleaseReadException(Exception):
    """Exception raised when a Release cannot be read, parsed, or verified."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Release read: {message}")


class ReleaseNotFoundException(ReleaseReadException):
    """Exception raised when a repository has neither a root `Release` nor an `InRelease`.

    The only read failure that means "no repository here": every other one is a
    repository that exists but cannot be trusted or parsed.
    """


class ReleaseWriteException(Exception):
    """Exception raised when a Release cannot be signed."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Release write: {message}")


class ReleaseFreshnessException(Exception):
    """Exception raised when a source Release is stale, expired, or badly dated."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Release freshness: {message}")


# Zone tokens apt accepts in a Release date; any other name would silently read as UTC
_RELEASE_DATE_ZONES = frozenset({"UTC", "GMT", "UT", "Z"})
_NUMERIC_ZONE = re.compile(r"[+-]\d{4}")
# `email.utils` drops a leading weekday that ends in a comma or is a weekday name; after it come
# exactly day, month, year, time, and zone, and it reads the zone from that fifth token
_WEEKDAYS = frozenset({"mon", "tue", "wed", "thu", "fri", "sat", "sun"})
_RELEASE_DATE_TOKENS = 5
# the asctime form -> [VALIDATION.md](VALIDATION.md#release-dates)
_ASCTIME_DATE = re.compile(
    r"[ \t]*(?:mon|tue|wed|thu|fri|sat|sun)"
    r"[ \t]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r"[ \t]+[0-9]{1,2}[ \t]+[0-9]{2}:[0-9]{2}:[0-9]{2}[ \t]+[0-9]{4}[ \t]*",
    re.IGNORECASE | re.ASCII,
)

# a continuation line of only blanks: apt continues the value over it, but a deb822 reader
# ends the stanza there, so it is written as the ` .` that stands for an empty line
_BLANK_CONTINUATION = re.compile(r"^[ \t]+$", re.MULTILINE)


def _parse_asctime(value: str) -> datetime:
    """Parse an asctime date and attach UTC."""
    # the pattern only gates the form; `email.utils` parses asctime and returns no zone
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        raise ValueError(f"not an RFC 2822 date: {quote_brief(value)}") from None
    return parsed.replace(tzinfo=UTC)


def parse_release_date(value: str) -> datetime:
    """Parse a Release date field such as `Date` or `Valid-Until`.

    Accepts an RFC 2822 date with an accepted zone, or an asctime date read as UTC
    -> [VALIDATION.md](VALIDATION.md#release-dates).

    Args:
        value: Raw field value.

    Raises:
        ValueError: If *value* is neither an RFC 2822 date with an accepted zone nor an asctime
            date.

    Returns:
        The zone-aware date.
    """
    if _ASCTIME_DATE.fullmatch(value):
        return _parse_asctime(value)
    tokens = value.split()
    if tokens and (tokens[0].endswith(",") or tokens[0].lower() in _WEEKDAYS):
        tokens = tokens[1:]
    zone = tokens[-1] if tokens else ""
    if zone.upper() not in _RELEASE_DATE_ZONES and not _NUMERIC_ZONE.fullmatch(zone):
        raise ValueError(f"not an RFC 2822 date with a UTC or numeric zone: {quote_brief(value)}")
    # past the fifth token a named zone would read as UTC behind an accepted last token
    if len(tokens) != _RELEASE_DATE_TOKENS:
        raise ValueError(f"not an RFC 2822 date: {quote_brief(value)}")
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        raise ValueError(f"not an RFC 2822 date: {quote_brief(value)}") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class Release(HexDigests):
    """Object to store Debian Release file data.

    Attributes:
        storage: The storage class of the repo.
        params: The input parameters of the repo.
        fields: The fields of the release, names compared without case
            -> [VALIDATION.md](VALIDATION.md#field-names).
        filename: The filename of the release.
        found_indices_files: List of all found Release files.
        hashfuns: Available hexdigest algorithms in data.
        content_sha256: SHA-256 of the loaded file content, for change detection; None
            until a load reads bytes.
        modified: Whether `save` has anything to write: set by a setup, or by whoever changes
            a loaded Release.
    """

    def __init__(self, storage: Storage, params: RepoParams) -> None:
        """Initialize Release object.

        Args:
            storage: The storage class of the repo.
            params: The input parameters of the repo.
        """
        self.storage = storage
        self.params = params
        super().__init__()
        self.reset()

    @property
    def fields(self) -> FieldMap:
        """The fields of the release, names compared without case."""
        return self._fields

    @fields.setter
    def fields(self, fields: Mapping[str, str] | Iterable[tuple[str, str]]) -> None:
        """Copy `fields` into a new FieldMap."""
        self._fields = FieldMap(fields)

    def reset(self) -> None:
        """Set everything a load or a setup fills to its empty value.

        `__init__` runs it too, so an override resets only its own fields and reads no state
        its subclass sets after `super().__init__()`.
        """
        self.modified = False
        self.filename: str | None = None
        self.found_indices_files: list[str] = []
        self._reset_parsed()

    def _reset_parsed(self) -> None:
        """Set everything a parse fills to its empty value.

        A load finds the file and, for the root Release, fetches its root digests before it
        parses, so those survive; a reload replaces the rest.
        """
        self.fields = {}
        self.digests = {}
        self.hashfuns: list[str] = []
        self.content_sha256: str | None = None

    def __repr__(self) -> str:
        """Return string representation of the Release object."""
        return "<empty>" if self.filename is None else self.filename

    @staticmethod
    def _fix_unindented_continuations(text: str) -> str:
        """Re-join bare continuation tokens that lack a leading space.

        Works around non-RFC-2822 Release files.

        RFC 2822 requires multi-value continuation lines to begin with whitespace (space or tab).
        Some repositories (e.g. ProxySQL) instead emit bare tokens on their own line without any
        leading whitespace:

            Architectures: amd64
            arm64
            Components: main

        Python's ``email.parser.Parser`` treats ``arm64`` as a new (invalid) field name and
        consumes ``Components: main`` as its value, silently dropping ``Components`` from the
        parsed result.  Without ``Components``, component selection falls back to the flat
        slot (``[FLAT_COMPONENT]``, ``/``), which then fails to load with a
        ``ComponentException``.

        This method detects such lines — non-blank, no leading whitespace, no ``:`` — and folds
        them back onto the previous line as space-separated tokens before the parser runs,
        **but only when the active field is in** ``_CONTINUATION_FIELDS``
        (``Architectures`` and ``Components``).  Hash-block fields (``MD5Sum``, ``SHA256``,
        etc.) are excluded: folding a stray token into a hash block shifts the
        ``(digest, size, filename)`` triple alignment and silently maps wrong digests to files
        without raising any error.
        It is a no-op for fully conforming Release files.
        """
        lines = text.splitlines(keepends=True)
        fixed: list[str] = []
        warned = False
        current_field: str | None = None
        for line in lines:
            stripped = line.rstrip("\n\r")
            if not stripped:
                # an empty line ends the paragraph: a token after it must not join the two
                current_field = None
            elif not stripped[0].isspace() and ":" in stripped:
                # normal header line — track which field we are in
                current_field = fold_name(stripped.split(":", 1)[0].strip())
            elif not stripped[0].isspace() and ":" not in stripped:
                # bare continuation token — fold only for known safe simple-value fields
                if fixed and current_field in _CONTINUATION_FIELDS:
                    fixed[-1] = fixed[-1].rstrip("\n\r") + " " + stripped + "\n"
                    if not warned:
                        logger.warning(
                            "Release: non-standard unindented continuation lines detected "
                            "and normalised"
                        )
                        warned = True
                    continue
                if current_field in _HASH_BLOCK_FIELDS:
                    # Discard stray bare tokens inside hash blocks.  If kept, the email
                    # parser treats the following indented hash entry as the stray token's
                    # continuation, silently emptying the hash field.
                    continue
            fixed.append(line)
        return "".join(fixed)

    def parse(self, enc_data: bytes) -> None:
        """Parse Release file fields from headers format.

        Args:
            enc_data: The encoded data to parse.

        Raises:
            ReleaseReadException: A line is neither a field, a continuation, nor empty.
        """
        try:
            data = enc_data.decode("utf-8")

        # because of possible encoding errors in some repositories
        # 'utf-8' codec can't decode byte 0x8b in position 1: invalid start byte
        except UnicodeDecodeError:
            data = enc_data.decode("latin-1")

        data = self._fix_unindented_continuations(data)
        parsed, more_paragraphs, unreadable = parse_stanza(data)
        # the fields after an unreadable line would be missing: Suite, Components, or a
        # digest block -> [VALIDATION.md](VALIDATION.md#blank-lines)
        if unreadable:
            raise ReleaseReadException("unreadable line: a Release field line needs a colon")
        if more_paragraphs:
            # apt reads the first paragraph, so freshness and the index set read it too
            logger.warning("Release: more than one paragraph; reading the first, as apt does")
        # `items()` keeps every repeat, so the last value wins, as apt reads it
        # -> [VALIDATION.md](VALIDATION.md#repeated-fields)
        self.fields = parsed.items()

        # a reload replaces the manifest: a key or algorithm the new file drops must
        # not survive from the previous parse
        self.digests = {}
        self.hashfuns = []
        # `fields` compares names without case, so a hash block matches whatever the case of
        # its name -> [VALIDATION.md](VALIDATION.md#field-names)
        for hashfun in SUPPORT_HASH_LIST:
            if hashfun in self.fields:
                self.hashfuns.append(hashfun)
                for hashstr, size, filename in parse_hash_block(self.fields[hashfun]):
                    if filename not in self.digests:
                        self.update_digests(filename, {"Size": str(size)})
                    self.update_digests(filename, {hashfun: hashstr})
                del self.fields[hashfun]

    def _component_release_path(self, comp: str, arch: str) -> str:
        """Compose the path of a per-component Release.

        One composition for the write and the read alike, so a written Release lands
        where the loader looks -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            comp: The component the Release belongs to.
            arch: The architecture the Release belongs to.

        Returns:
            The storage path of the component Release.
        """
        filename = self.params.indices_path(f"{self.params.arch_dir(arch)}/Release", comp)
        return filename

    @staticmethod
    def _require_coordinates(comp: str, arch: str) -> None:
        """Refuse an empty component or architecture for a per-component Release.

        Either one empty would compose a path over the root Release or under
        `binary-/` -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Raises:
            ValueError: `comp` or `arch` is empty.
        """
        if not comp or not arch:
            raise ValueError(f"component Release needs a component and an arch: {comp!r} {arch!r}")

    @property
    def is_loaded(self) -> bool:
        """Whether a load read Release bytes that a reset has not cleared since.

        Returns:
            True after a successful `load`, `load_component`, or parse of loaded bytes.
        """
        return self.content_sha256 is not None

    def _parse_loaded(self, data: bytes) -> None:
        """Parse loaded Release bytes and record their hash for change detection.

        A reload replaces the previous parse, so an empty file leaves the Release unloaded
        rather than keeping the fields and hash it replaced.
        """
        self._reset_parsed()
        if data:
            self.parse(data)
            self.content_sha256 = hashlib.sha256(data).hexdigest()
        if self.hashfuns:
            logger.debug("Available hexdigests: %s", self.hashfuns)

    def load_component(self, comp: str, arch: str, root_release: HexDigests) -> bool:
        """Load the per-component Release of one architecture.

        Args:
            comp: The component to load.
            arch: The architecture to load.
            root_release: The root Release whose digest table lists the file; an unlisted file
                is absent. The recorded size and digests are checked only when digest
                verification is on.

        Raises:
            ValueError: `comp` or `arch` is empty.
            ChecksumException: Checksum mismatch against the root Release, or a file larger than
                the size the root Release records.
            ReleaseReadException: The file is larger than `MAX_RELEASE_BYTES`, whatever size
                the root Release records, or holds an unreadable line.

        Returns:
            True if the Release file was loaded, False when the root Release does not list it
            or storage lacks or refuses it. A load starts from empty, so a False result keeps
            nothing of an earlier load.
        """
        self._require_coordinates(comp, arch)
        self.reset()
        filename = self._component_release_path(comp, arch)
        key = self.params.release_key(filename)
        # an unlisted per-arch Release is absent, never probed
        # -> [VALIDATION.md](VALIDATION.md#index-loading)
        if key not in root_release.digests:
            logger.debug("%s not in Release...", quote_brief(filename))
            return False
        # a refused one reads as missing: the root Release still vouches for the index beside it
        # -> [VALIDATION.md](VALIDATION.md#index-loading)
        if not Probe(self.storage).exists(filename):
            logger.debug("%s not exist...", quote_brief(filename))
            return False
        self.filename = filename
        self.found_indices_files = [filename]

        checked = self.params.verify_digests
        recorded = root_release.recorded_size(key) if checked else None
        # a recorded size tightens the cap, never lifts it
        # -> [VALIDATION.md](VALIDATION.md#object-sizes)
        limit = MAX_RELEASE_BYTES if recorded is None else min(recorded, MAX_RELEASE_BYTES)
        try:
            data = read_capped(self.storage, filename, limit)
        except SizeLimitError as exc:
            if recorded is None or recorded > MAX_RELEASE_BYTES:
                raise ReleaseReadException(f"{exc}.") from exc
            raise ChecksumException(
                f"{quote_brief(key)} is larger than the root Release records."
            ) from exc
        if checked and not root_release.verify_digests(key, calc_digests(data)):
            raise ChecksumException(f"{quote_brief(key)} checksum mismatch.")

        self._parse_loaded(data)
        logger.info(
            "Component=%s Storage=%s Release: %s",
            quote_brief(comp),
            self.storage.get_type(),
            _brief_fields(self.fields),
        )
        return True

    def serialize(self) -> str:
        """Serialize Release file data to headers format.

        Values are written verbatim, as `Package.serialize` writes a stanza: multi-line values
        keep their continuation lines, non-ASCII text stays UTF-8, and nothing is rewrapped;
        only a blank continuation line becomes ` .`
        -> [VALIDATION.md](VALIDATION.md#release-fields).

        Returns:
            The serialized Release file fields.
        """
        # a FieldMap holds one spelling per name, so Deb822 has none to merge
        # -> [VALIDATION.md](VALIDATION.md#field-names)
        fields = {
            field: _BLANK_CONTINUATION.sub(" .", value) for field, value in self.fields.items()
        }
        ret = Deb822(fields).dump().rstrip()

        if self.hashfuns:
            for hashfun in self.hashfuns:
                # a record sits in the blocks its digests cover: a parsed upstream Release
                # may list a file in one block only, and is written back the same way
                hlist = [
                    f"{filesums[hashfun]} {filesums['Size']:>16} {filename}"
                    for filename, filesums in self.digests.items()
                    if hashfun in filesums
                ]
                if hlist:
                    ret += f"\n{hashfun}:\n " + "\n ".join(hlist)

        return ret

    def save(self) -> dict[str, str] | None:
        """Save Release file when it changed.

        A per-component Release is written where it was read and never signed; a root one
        -> `RootRelease`.

        Raises:
            ReleaseWriteException: A root Release cannot be signed.

        Returns:
            The digests of the saved file, or None when nothing was written.
        """
        if self.filename is None:
            return None

        if not self.modified:
            logger.debug("%s not modified.", quote_brief(self.filename))
            return None

        return calc_digests(self._put())

    def _put(self) -> bytes:
        """Write the serialized Release to its file.

        Returns:
            The bytes written.
        """
        assert self.filename is not None, "put without a file"
        enc_data = self.serialize().encode("utf-8")
        logger.info("Save %s...", quote_brief(self.filename))
        self.storage.put(self.filename, enc_data)
        return enc_data

    def dump(self) -> dict[str, Any]:
        """Dump Release object to a dict.

        Returns:
            A dict representation of the Release object: the indices filenames, the fields as a
            plain dict copy (JSON output cannot serialize a `FieldMap`), and the digests.
        """
        return {
            "files": self.found_indices_files,
            "data": dict(self.fields),
            "digests": self.digests,
        }

    def get_indices_paths(self) -> list[str]:
        """Get list of all found indices filenames.

        Returns:
            A list of filenames.
        """
        return self.found_indices_files

    def listed_files(self) -> list[IndexEntry]:
        """Get every file the digest block of this Release lists, an index or not.

        The Release lists paths relative to the layout prefix; this maps each
        one to its full storage path. Entries are not checked against storage, so a
        path listed but not published by the repository is still returned. A root Release
        file is left out: only the load tells whether the repository has it
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            One entry per digest block record that names no root Release file, sorted by key.
        """
        return [
            IndexEntry(key, self.params.indices_path(key), digests)
            for key, digests in sorted(self.digests.items())
            if key not in ROOT_RELEASE_KEYS
        ]

    def listed_indices(self) -> list[IndexEntry]:
        """Get the files `listed_files` returns whose key can be an index of the layout.

        A Release can also list a package or another file
        -> [VALIDATION.md](VALIDATION.md#filename-safety).

        Returns:
            One entry per listed index, sorted by key.
        """
        return [entry for entry in self.listed_files() if self.params.is_index_key(entry.key)]

    def date(self, field: str) -> datetime | None:
        """Get a date field of the Release.

        Args:
            field: Field name, `Date` or `Valid-Until`.

        Raises:
            ValueError: If the field is present but malformed.

        Returns:
            The zone-aware date, or None when the field is absent.
        """
        value = self.fields.get(field)
        return None if value is None else parse_release_date(value)

    def is_empty(self) -> bool:
        """Check if Release object is empty.

        Returns:
            True if the Release object is empty, False otherwise.
        """
        return bool(len(self.fields) == 0)

    def setup_component(self, comp: str, arch: str) -> None:
        """Start a new per-component Release of one architecture.

        Args:
            comp: The component.
            arch: The architecture.

        Raises:
            ValueError: `comp` or `arch` is empty.
        """
        self._require_coordinates(comp, arch)
        self.fields = {"Component": comp, "Architecture": arch}
        self._start_file(self._component_release_path(comp, arch))

    def _start_file(self, filename: str) -> None:
        """Point this Release at a new file to write with every supported digest."""
        self.hashfuns = list(SUPPORT_HASH_LIST)
        self.filename = filename
        self.found_indices_files = [filename]
        self.modified = True


class RootRelease(Release):
    """The root Release of a repository: loaded and signed at the layout's root paths.

    A root save writes the layout's `Release` whichever form the load read, then signs
    it or removes its stale signatures -> [CRYPTO.md](CRYPTO.md#gpg).

    Attributes:
        gpg: The GnuPG object, None where none verifies or signs.
        root_digests: Release key → digests of each root Release file as the last load fetched it.
        root_files: Storage path → bytes of the same files as fetched, signatures included.
    """

    root_digests: dict[str, dict[str, str]]
    root_files: dict[str, bytes]

    def __init__(self, storage: Storage, params: RepoParams, gpg: GnuPG | None = None) -> None:
        """Initialize RootRelease object.

        Args:
            storage: The storage class of the repo.
            params: The input parameters of the repo.
            gpg: Optional GnuPG object. Defaults to None.
        """
        self.gpg: GnuPG | None = gpg
        super().__init__(storage, params)

    def reset(self) -> None:
        """Reset RootRelease object to defaults, dropping the fetched root files too."""
        super().reset()
        self.root_digests = {}
        self.root_files = {}

    def _put(self) -> bytes:
        """Write the layout's root `Release`, then sign it or drop its stale signatures.

        Raises:
            ReleaseWriteException: In `READ_SIGNED_UNVERIFIED` no `GnuPG` signs it, and
                saving unsigned would drop the signatures it was read with.

        Returns:
            The bytes written.
        """
        mode = self.signature_mode
        if mode is SignatureMode.READ_SIGNED_UNVERIFIED:
            raise ReleaseWriteException(
                "GPG verification is on but no GnuPG signs the root Release; "
                "refusing to save it unsigned"
            )
        self.filename = self.params.indices_path("Release")
        enc_data = super()._put()
        if mode is SignatureMode.VERIFY_AND_SIGN:
            self._sign_gpg(enc_data)
        else:
            self._remove_root_signatures()
        return enc_data

    def component_tokens(self) -> ReleaseTokens:
        """Read the `Components` tokens, dropping those unsafe as storage directories.

        A token names a storage directory, so an unsafe one is dropped like a bad architecture
        token -> [VALIDATION.md](VALIDATION.md#debian-source-strings); one ending in an index
        directory would claim the indices of the component above it, and one deeper than
        `MAX_COMPONENT_SEGMENTS` would grow the names a key splits against, so each is dropped
        too -> [VALIDATION.md](VALIDATION.md#index-selection).

        Returns:
            The kept and dropped tokens; `field` is None without `Components`.
        """
        if "Components" not in self.fields:
            return ReleaseTokens(None, [], [])
        kept: list[str] = []
        dropped: list[DroppedToken] = []
        for name in self.fields["Components"].split():
            if not is_safe_name(name):
                dropped.append(DroppedToken(name, DropReason.UNSAFE_NAME))
            elif ends_in_index_dir(name):
                dropped.append(DroppedToken(name, DropReason.INDEX_DIR))
            elif cut_to_component_depth(name) != name:
                dropped.append(DroppedToken(name, DropReason.TOO_DEEP))
            else:
                kept.append(name)
        return ReleaseTokens("Components", kept, dropped)

    def arch_tokens(self) -> ReleaseTokens:
        """Read the declared architectures, skipping `all`, dropping malformed tokens.

        Reads `Architectures`, else the singular `Architecture`. A token that is not a
        well-formed architecture name is remote metadata steering a storage path, so it is
        dropped -> [VALIDATION.md](VALIDATION.md#architectures).

        Returns:
            The kept and dropped tokens; `field` is None without either field.
        """
        fields = ("Architectures", "Architecture")
        field = next((name for name in fields if name in self.fields), None)
        if field is None:
            return ReleaseTokens(None, [], [])
        return ReleaseTokens(field, *_arch_tokens(self.fields[field].split()))

    def listed_arch_tokens(self, components: Iterable[str]) -> ReleaseTokens:
        """Read the binary architectures this Release lists a `Packages` index for.

        Only the given components count; `all` is skipped and a directory name that is not an
        architecture token is dropped, as a field token is
        -> [VALIDATION.md](VALIDATION.md#architectures).

        Args:
            components: The selected components.

        Returns:
            The kept and dropped names, in index order; `field` is None.
        """
        selected = set(components)
        listed_archs: list[str] = []
        for key in self.digests:
            listed = parse_listed_index(key)
            if listed is not None and listed.head in selected and listed.arch is not None:
                listed_archs.append(listed.arch)
        return ReleaseTokens(None, *_arch_tokens(listed_archs))

    def reads_arch_all(self) -> bool:
        """Report whether apt reads the `binary-all` indices of this Release.

        `No-Support-for-Architecture-all: Packages` says every binary index lists the `all`
        packages too, as Debian's do. apt takes a Release without an `Architectures` token to
        support every architecture, and never reads the singular `Architecture`
        -> [VALIDATION.md](VALIDATION.md#architectures).

        Returns:
            True when `Architectures` lists `all` or has no token, and that field does not name
            `Packages`.
        """
        declared = self.fields.get("Architectures", "").split()
        unsupported = self.fields.get("No-Support-for-Architecture-all", "").split()
        return (not declared or ARCH_ANY in declared) and BINARY_INDEX_NAME not in unsupported

    def merge_components(self, names: Iterable[str]) -> None:
        """Append `names` to the raw `Components` field, keeping every token already listed.

        The raw field is merged, not the kept tokens, so a listed component a load did not
        select, or dropped, survives the save
        -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        `names` already passed the boundary rule, without whitespace
        -> [VALIDATION.md](VALIDATION.md#debian-source-strings); the reader's index-directory
        and depth rules are not applied again, since an operator may select `main/source`
        -> [VALIDATION.md](VALIDATION.md#index-selection).

        Args:
            names: The component names to list.
        """
        listed = self.fields.get("Components", "").split()
        self.fields["Components"] = " ".join(dict.fromkeys([*listed, *names]))

    def merge_architectures(self, names: Iterable[str]) -> None:
        """Append `names` to the field that declares the architectures, keeping every token.

        That is `Architectures` with a token, else a singular `Architecture` that keeps one. A
        Release without either is left so: apt then reads every listed index, and a first token
        would hide the others -> [VALIDATION.md](VALIDATION.md#repository-index-paths).

        Args:
            names: The architecture names to list, under the token rule.
        """
        declared = self.arch_tokens()
        if declared.field is None:
            return
        listed = self.fields[declared.field].split()
        missing = [name for name in dict.fromkeys(names) if name not in listed]
        # with nothing to add, a wrapped field keeps its lines
        if missing and (declared.kept or (declared.field == "Architectures" and listed)):
            self.fields[declared.field] = " ".join([*listed, *missing])

    @property
    def signature_mode(self) -> SignatureMode:
        """How a root load and save treat signatures, from the GPG switch and the `GnuPG`.

        GPG verification also turns signing on -> [CRYPTO.md](CRYPTO.md#verification-switches).

        Returns:
            The mode; the one place `params.verify_gpg` and `gpg` are combined.
        """
        if not self.params.verify_gpg:
            return SignatureMode.OFF
        if self.gpg is None:
            return SignatureMode.READ_SIGNED_UNVERIFIED
        return SignatureMode.VERIFY_AND_SIGN

    def _find_root_files(self) -> tuple[bool, str]:
        """Find the root Release files in storage and pick the one to parse.

        A refused file reads as missing, with a warning, while the load can go on without it
        -> [CRYPTO.md](CRYPTO.md#gpg).

        Raises:
            ReleaseNotFoundException: Neither `Release` nor `InRelease` exists.
            ReleaseReadException: Signatures are checked and neither `Release.gpg` nor
                `InRelease` exists.
            StorageException: A probe fails, or the load needs a file the storage refuses.

        Returns:
            Whether to parse `InRelease`, and the file to parse.
        """
        # the layout decides the prefix -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
        release_path = self.params.indices_path("Release")
        release_gpg_path = self.params.indices_path("Release.gpg")
        inrelease_path = self.params.indices_path("InRelease")

        probe = Probe(self.storage)
        release_path_exists = probe.exists(release_path)
        release_gpg_path_exists = probe.exists(release_gpg_path)
        inrelease_path_exists = probe.exists(inrelease_path)

        # Release or InRelease not found
        if not (release_path_exists or inrelease_path_exists):
            # callers take a missing Release for an empty repository, which a refusal does not show
            probe.raise_if_refused()
            raise ReleaseNotFoundException(f"File not found: {release_path} or {inrelease_path}")

        # a detached signature signs `Release` alone, so without one it is never verified and
        # never mirrored -> [CRYPTO.md](CRYPTO.md#gpg)
        if release_gpg_path_exists and not release_path_exists:
            logger.warning("%s signs no %s. Skipped.", release_gpg_path, release_path)
            release_gpg_path_exists = False

        # an unsigned Release reads as-is when no signature is checked
        # -> [CRYPTO.md](CRYPTO.md#verification-switches)
        mode = self.signature_mode
        if mode is SignatureMode.VERIFY_AND_SIGN and not (
            release_gpg_path_exists or inrelease_path_exists
        ):
            probe.raise_if_refused()
            raise ReleaseReadException(
                f"GPG signature file missing: {release_gpg_path} or {inrelease_path}"
            )

        for path, refusal in probe.refused.items():
            logger.warning("%s refused, read as missing: %s", path, brief_error(refusal))

        self.found_indices_files = [
            path
            for path, exists in (
                (release_path, release_path_exists),
                (release_gpg_path, release_gpg_path_exists),
                (inrelease_path, inrelease_path_exists),
            )
            if exists
        ]

        # with verification on, a Release without its detached signature is read from InRelease
        # even when no GnuPG checks it here, as the sync target: the verified source reads the
        # same form, so both hash the same body -> [CRYPTO.md](CRYPTO.md#gpg)
        prefers_signed_form = mode is not SignatureMode.OFF and not release_gpg_path_exists
        use_inrelease = inrelease_path_exists and (not release_path_exists or prefers_signed_form)
        return use_inrelease, inrelease_path if use_inrelease else release_path

    def _verify_gpg(self, data: bytes, detach_sign: bytes | None = None) -> bytes:
        """Verify GPG signature.

        Args:
            data: The data to verify.
            detach_sign: The detached signature. Defaults to None.

        Returns:
            The verified data.
        """
        # only reached in `VERIFY_AND_SIGN`, so a missing GnuPG is a caller bug,
        # never an unverified load
        assert self.gpg is not None, "signature check without GnuPG"

        if detach_sign is None:
            logger.debug("Verify signed InRelease...")
            return self.gpg.verify(data)
        logger.debug("Verify detached GPG signature...")
        return self.gpg.verify(data, detach_sign=detach_sign)

    def _load_root_files(self, use_inrelease: bool) -> bytes:
        """Fetch every root Release file once and check each signature present.

        No digest block vouches for these files, so their bytes and digests are recorded here: a
        sync writes the bytes this load fetched, never a second fetch of them
        -> [CRYPTO.md](CRYPTO.md#verification-order).

        Args:
            use_inrelease: Whether `InRelease` is the file to parse.

        Raises:
            ChecksumException: Both `InRelease` and `Release` are present and their
                contents differ.
            GPGVerifyException: A signature present does not verify, `InRelease` is malformed, or
                gpg may not verify a signed file whole.
            ReleaseReadException: A root Release file is larger than `MAX_RELEASE_BYTES`.

        Returns:
            The verified content of the file to parse.
        """
        fetched: dict[str, bytes] = {}
        for path in self.found_indices_files:
            try:
                fetched[path] = read_capped(self.storage, path, MAX_RELEASE_BYTES)
            except SizeLimitError as exc:
                raise ReleaseReadException(f"{exc}.") from exc
        # by storage path: `release_key` also maps a `Release` outside the layout to a root
        # key, and that one is another file
        self.root_files = fetched
        raw = {self.params.release_key(path): data for path, data in fetched.items()}
        self.root_digests = {key: calc_digests(data) for key, data in raw.items()}

        if self.signature_mode is SignatureMode.VERIFY_AND_SIGN:
            # both forms are mirrored and apt prefers `InRelease`, so neither vouches for the other
            if "Release" in raw and "Release.gpg" in raw:
                self._verify_gpg(raw["Release"], detach_sign=raw["Release.gpg"])
            if "InRelease" in raw:
                raw["InRelease"] = self._verify_gpg(raw["InRelease"])
            # only the parsed form is checked for freshness, and apt prefers `InRelease`,
            # so a mirrored pair must say the same -> [CRYPTO.md](CRYPTO.md#gpg)
            if (
                "InRelease" in raw
                and "Release" in raw
                and raw["InRelease"] != canonical_text(raw["Release"])
            ):
                raise ChecksumException("Release and InRelease carry different content.")
        elif use_inrelease:
            # unverified, as under `--skip-verify-gpg` or for a sync target, yet the signed
            # body still holds the fields and the Date a source must not undercut
            # -> [CRYPTO.md](CRYPTO.md#release-freshness)
            raw["InRelease"] = cleartext_body(raw["InRelease"])

        return raw["InRelease" if use_inrelease else "Release"]

    def load(self) -> None:
        """Load the root Release file, verifying its signatures when they are checked.

        Raises:
            ReleaseNotFoundException: Neither a root `Release` nor an `InRelease` exists.
            ReleaseReadException: Signatures are checked and the root Release has none, or
                it holds an unreadable line.
            GPGVerifyException: A signature present does not verify, `InRelease` is malformed, or
                gpg may not verify a signed file whole.
            ChecksumException: `Release` and `InRelease` carry different content.
            StorageException: The storage fails to probe or read a root Release file, or refuses
                one the load needs.
        """
        use_inrelease, self.filename = self._find_root_files()
        self._parse_loaded(self._load_root_files(use_inrelease))
        logger.info(
            "Repo: Storage=%s Release: %s", self.storage.get_type(), _brief_fields(self.fields)
        )

    def setup(self, fields: Mapping[str, str] | None = None) -> None:
        """Start a new root Release.

        Args:
            fields: Initial fields, copied; the generated identity fields are added to them.
                Defaults to None (keep the current ones).
        """
        # a new root Release is named after its dist, which every repo that saves one has
        dist = self.params.dist
        assert dist is not None
        if fields is not None:
            self.fields = fields
        self.fields.update(
            {
                "Origin": dist,
                "Label": dist,
                "Suite": dist,
                "Codename": dist,
                "Description": "Generated by debkit",
            }
        )
        self._start_file(self.params.indices_path("Release"))

    def _sign_gpg(self, enc_data: bytes) -> None:
        """Sign the root Release into the layout's `InRelease` and `Release.gpg`.

        Args:
            enc_data: The encoded root Release to sign.

        Raises:
            ReleaseWriteException: GnuPG sign error, or text that would not verify once signed
        """
        # only reached in `VERIFY_AND_SIGN`, so a missing GnuPG is a caller bug
        assert self.gpg is not None, "signing without GnuPG"

        for detach, name, message in (
            (False, "InRelease", "Save signed InRelease..."),
            (True, "Release.gpg", "Save detached GPG signature..."),
        ):
            # written as gpg returned it: the body keeps the bytes the signature covers
            try:
                signed = self.gpg.sign(enc_data, detach=detach)
            except PartlyVerifiedTextError as exc:
                raise ReleaseWriteException(f"refusing to sign the root Release: {exc}") from exc
            if not signed:
                raise ReleaseWriteException(_GPG_ERR_MSG)
            logger.info(message)
            self.storage.put(self.params.indices_path(name), signed)

    def _remove_root_signatures(self) -> None:
        """Delete the root `InRelease` and `Release.gpg` an unsigned save leaves stale.

        Both sign the previous content, so apt would read a hash mismatch or a bad
        signature -> [CRYPTO.md](CRYPTO.md#verification-switches).
        """
        for path in (
            self.params.indices_path("InRelease"),
            self.params.indices_path("Release.gpg"),
        ):
            try:
                self.storage.delete(path)
            except StorageNotFoundException:
                continue
            logger.warning("Release saved unsigned: removed stale signature %s", path)
            self.found_indices_files = [f for f in self.found_indices_files if f != path]

    def _signed_date(self, field: str) -> datetime | None:
        """Get a date field of this source Release, refusing a malformed one."""
        try:
            return self.date(field)
        except ValueError as exc:
            raise ReleaseFreshnessException(f"source {field} is {exc}") from None

    def check_fresh_against(self, target_date: str | None, now: datetime) -> None:
        """Refuse this source Release when it is expired or older than the target.

        A signature proves who signed a Release, not that it is current: a replayed
        older Release would roll the target back, and the sync would delete every newer
        object the target indices name -> [CRYPTO.md](CRYPTO.md#release-freshness).

        Args:
            target_date: The target Release `Date` as read, None when it has none or was not
                loaded.
            now: Zone-aware current time.

        Raises:
            ReleaseFreshnessException: This Release is expired, has no `Date` while the
                target has one, is older than the target, or carries a malformed date.
        """
        valid_until = self._signed_date("Valid-Until")
        source_date = self._signed_date("Date")

        if valid_until is not None and valid_until < now:
            raise ReleaseFreshnessException(
                f"source Release expired at {quote_brief(self.fields['Valid-Until'])}"
            )

        if target_date is None:
            return
        try:
            target_dated = parse_release_date(target_date)
        except ValueError as exc:
            logger.warning("Target Release Date is %s; not compared with the source", exc)
            return

        if source_date is None:
            raise ReleaseFreshnessException(
                "source Release has no Date; the target Release is dated "
                f"{quote_brief(target_date)}"
            )
        if source_date < target_dated:
            raise ReleaseFreshnessException(
                f"source Release dated {quote_brief(self.fields['Date'])} is older than the "
                f"target Release dated {quote_brief(target_date)}"
            )


@dataclass(frozen=True, kw_only=True)
class ReleaseSelection:
    """The components and architectures one read of the root Release selects.

    `Repo.get_archs`, `Repo.load`, and the mirror index set each take one from
    `select_from_release` and log what it dropped, so the lines logged name what the selection
    used -> [VALIDATION.md](VALIDATION.md#architectures).

    Attributes:
        components: The component names selected.
        archs: The architecture names selected.
        component_tokens: The `Components` tokens read; None when the source string lists the
            components or the Release has no such field.
        declared: The root Release's own architecture tokens, read whatever selects.
        listed: The listed index paths' architectures; None unless they select.
        components_missing: The `Components` field decided, but a componented Release has none,
            so the flat slot stands in.
        flat_listed_count: How many components a flat Release lists when it lists more than its one
            slot takes; None otherwise.

    It is not cached: `setup` and `save` rewrite the Release fields, a sync's reload must not
    log a drop again (the `Repo` walks dedupe per repository instead), and selecting costs one
    pass over them.
    """

    components: list[str]
    archs: list[str]
    component_tokens: ReleaseTokens | None
    declared: ReleaseTokens
    listed: ReleaseTokens | None
    components_missing: bool
    flat_listed_count: int | None


class _ComponentChoice(NamedTuple):
    """What `_select_components` decided, for `ReleaseSelection` to carry."""

    names: list[str]
    tokens: ReleaseTokens | None
    missing: bool
    flat_listed_count: int | None


def _select_components(release: RootRelease, params: RepoParams) -> _ComponentChoice:
    """Select the components, reading the Release `Components` field only when it decides.

    Args:
        release: The loaded root Release.
        params: The repository parameters.

    Returns:
        The component names, the `Components` tokens read, or None when none were, whether a
        componented Release lacked the field, and how many components a flat one cut to one.
    """
    if isinstance(params.components, list):
        return _ComponentChoice(
            list(params.components), None, missing=False, flat_listed_count=None
        )
    if "Components" not in release.fields:
        return _ComponentChoice(
            [FLAT_COMPONENT], None, missing=not params.is_flat, flat_listed_count=None
        )
    tokens = release.component_tokens()
    # a flat layout names one index file whatever the component, so a second slot over it
    # would save last and drop what the first one changed
    # -> [VALIDATION.md](VALIDATION.md#repository-index-paths)
    if params.is_flat:
        listed = len(tokens.kept) if len(tokens.kept) > 1 else None
        return _ComponentChoice(
            tokens.kept[:1] or [FLAT_COMPONENT], tokens, missing=False, flat_listed_count=listed
        )
    return _ComponentChoice(tokens.kept, tokens, missing=False, flat_listed_count=None)


def select_from_release(release: RootRelease, params: RepoParams) -> ReleaseSelection:
    """Select the components and architectures, reading each Release field once; logs nothing.

    The source string's components win, else the Release `Components` field, else the flat slot.
    The `--architectures` selection wins; without one the Release tokens decide. A Release whose
    `Architectures` field keeps no token but `source` also selects `all` when it lists it, so a
    repository of `all` packages alone does not read as empty; one without the field selects the
    empty arch of a flat repo, or the binary architectures a componented one lists indices for
    -> [VALIDATION.md](VALIDATION.md#architectures).

    Args:
        release: The loaded root Release.
        params: The repository parameters.

    Returns:
        The selection and the tokens read for it.
    """
    choice = _select_components(release, params)
    components = choice.names
    declared = release.arch_tokens()
    listed = None
    if isinstance(params.archs, list) and params.archs:
        archs = list(params.archs)
    elif declared.kept or declared.field == "Architectures":
        archs = list(declared.kept)
        declares_all = ARCH_ANY in release.fields.get("Architectures", "").split()
        if declares_all and set(archs) <= {SOURCE_ARCH}:
            archs.append(ARCH_ANY)
    elif params.is_flat:
        archs = [""]
    else:
        listed = release.listed_arch_tokens(components)
        archs = sorted(set(listed.kept))
    return ReleaseSelection(
        components=components,
        archs=archs,
        component_tokens=choice.tokens,
        declared=declared,
        listed=listed,
        components_missing=choice.missing,
        flat_listed_count=choice.flat_listed_count,
    )
