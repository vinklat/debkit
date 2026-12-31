"""Debian hash blocks and the per-file digest table of a `Release` or index.

The digest helpers and the algorithm-name lists come from `txstore`; this module owns what
is Debian-specific on top of them -> [CRYPTO.md](CRYPTO.md#checksums).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager

from txstore import COMPARE_HASH_LIST, StorageTooLargeException, compare_digests

from debkit._escape import quote_brief

__all__ = [
    "CHECKSUMS_SHA256",
    "CHECKSUM_FIELDS",
    "ChecksumException",
    "HexDigests",
    "contradicts_size",
    "has_sha",
    "largest_recorded_size",
    "parse_hash_block",
    "parse_size",
    "refuse_past_recorded_size",
]

# The longest `Size` read as a byte count: every 64-bit size fits, and the bound keeps an
# overlong run away from `int()`
MAX_SIZE_DIGITS = 20

# A `Sources` or `.changes` hash-block field -> the algorithm its digests are in; a `Release`
# names its hash fields after the algorithm itself -> [CRYPTO.md](CRYPTO.md#checksums)
CHECKSUMS_SHA256 = "Checksums-Sha256"
CHECKSUM_FIELDS = {
    "Files": "MD5Sum",
    "Checksums-Sha1": "SHA1",
    CHECKSUMS_SHA256: "SHA256",
    "Checksums-Sha512": "SHA512",
}


def has_sha(record: Mapping[str, object]) -> bool:
    """Report whether a digest record holds an algorithm `compare_digests` matches on.

    Args:
        record: Digest record keyed by algorithm name; other keys are ignored.

    Returns:
        True when the record carries a SHA digest; an MD5-only or empty one cannot tell bytes
        apart -> [CRYPTO.md](CRYPTO.md#checksums).
    """
    return any(algorithm in record for algorithm in COMPARE_HASH_LIST)


def parse_size(value: object) -> int | None:
    """Read a `Size` field as a byte count.

    Args:
        value: The field value.

    Returns:
        The byte count, or None when the value is not a run of at most `MAX_SIZE_DIGITS` ASCII
        digits -> [VALIDATION.md](VALIDATION.md#object-sizes).
    """
    size = str(value)
    # an overlong run would make `int()` raise past the CLI's exception groups
    if len(size) > MAX_SIZE_DIGITS or not (size.isascii() and size.isdigit()):
        return None
    return int(size)


def largest_recorded_size(records: Iterable[Mapping[str, str]]) -> int | None:
    """Get the cap the records one object is checked against set: the largest `Size`.

    Any of the records may verify the object, so one without a well-formed `Size` lifts the
    cap instead of leaving a smaller record to refuse an object it verifies
    -> [VALIDATION.md](VALIDATION.md#object-sizes).

    Args:
        records: Each record listing the object, with its digests and `Size`.

    Returns:
        The largest recorded size, or None when no record lists the object or one lists no
        well-formed size.
    """
    largest: int | None = None
    for record in records:
        size = parse_size(record.get("Size", ""))
        if size is None:
            return None
        largest = size if largest is None else max(largest, size)
    return largest


def contradicts_size(records: Iterable[Mapping[str, str]], size: int) -> bool:
    """Report whether a size alone shows that no record verifies an object.

    Args:
        records: Each record listing the object, with its digests and `Size`.
        size: The size of the object in bytes.

    Returns:
        True when every record names another size; False when no record lists the object, or one
        lists no well-formed size and so may still verify it.
    """
    sizes = {parse_size(record.get("Size", "")) for record in records}
    return bool(sizes) and None not in sizes and size not in sizes


def parse_hash_block(text: str) -> list[tuple[str, str, str]]:
    """Split a Debian hash block into `(hexdigest, size, filename)` triples.

    A hash block is the multi-line value of a `Release` hash field, a
    `Checksums-<algorithm>` field, or the `Files` field of a `Sources` stanza:
    whitespace-separated runs of three tokens. A trailing partial run is dropped.
    The five-column `Files` field of a `.changes` file has a different shape and does
    not belong here -> [CRYPTO.md](CRYPTO.md#checksums).

    Args:
        text: Field value, continuation indentation included.

    Returns:
        One triple per complete run, in file order.
    """
    parts = re.split(r"\s+", text.strip())
    return list(zip(*[iter(parts)] * 3, strict=False))


class ChecksumException(Exception):
    """Exception raised for digest mismatch or distrustful object failures."""

    def __init__(self, message: str) -> None:
        """Initialize the exception with a checksum error message.

        Args:
            message: Explanation of the error.
        """
        super().__init__(f"Checksum: {message}")


@contextmanager
def refuse_past_recorded_size(path: str, size: int | None) -> Iterator[None]:
    """Name a capped read's refusal as a checksum failure.

    Wrap only a read capped at `size` from a checked record: the object then contradicts its
    own record -> [VALIDATION.md](VALIDATION.md#object-sizes).

    Args:
        path: The object path, for the message.
        size: The recorded `Size` the read was capped at.

    Yields:
        Control to the capped read.

    Raises:
        ChecksumException: If the read raises `StorageTooLargeException`.
    """
    try:
        yield
    except StorageTooLargeException as exc:
        raise ChecksumException(
            f"{quote_brief(path)} is larger than the {size} bytes recorded for it"
        ) from exc


class HexDigests:
    """Class for managing checksums of files.

    Attributes:
        digests: The checksums of files.
    """

    def __init__(self) -> None:
        """Initialize the HexDigests object."""
        self.digests: dict[str, dict[str, str]] = {}

    def verify_digests(self, filename: str, incoming_digests: dict[str, str]) -> bool:
        """Verify checksum of a file.

        Args:
            filename: The filename to verify.
            incoming_digests: The checksums to verify.

        Returns:
            True if the checksum is valid, False otherwise.
        """
        if filename not in self.digests:
            return False

        return compare_digests(self.digests[filename], incoming_digests)

    def recorded_size(self, filename: str) -> int | None:
        """Get the `Size` the digest table records for a file.

        Args:
            filename: The filename to look up.

        Returns:
            The recorded size, or None when the file or a well-formed size is not recorded.
        """
        return parse_size(self.digests.get(filename, {}).get("Size", ""))

    def update_digests(self, filename: str, incoming_digests: dict[str, str]) -> None:
        """Update checksums of a file.

        Args:
            filename: The filename to update.
            incoming_digests: The checksums to update.
        """
        if filename not in self.digests:
            self.digests[filename] = {}

        self.digests[filename].update(incoming_digests)
