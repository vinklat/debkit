"""Debian hash blocks and `HexDigests` in `debkit.repo.hashes` (CRYPTO.md#checksums)."""

from __future__ import annotations

import pytest
from txstore import StorageException, StorageTooLargeException, calc_digests

from debkit.repo.hashes import (
    ChecksumException,
    HexDigests,
    contradicts_size,
    has_sha,
    largest_recorded_size,
    parse_hash_block,
    parse_size,
    refuse_past_recorded_size,
)


def test_verify_digests_refuses_an_md5_only_entry() -> None:
    """A Release entry listing only MD5Sum cannot vouch for a file."""
    hexdigests = HexDigests()
    hexdigests.digests["main/binary-amd64/Packages"] = {"MD5Sum": calc_digests(b"x")["MD5Sum"]}
    assert hexdigests.verify_digests("main/binary-amd64/Packages", calc_digests(b"x")) is False


# --- parse_hash_block ----------------------------------------------------------------------------


def test_parse_hash_block_yields_one_triple_per_line() -> None:
    """A hash block is a run of `(digest, size, filename)` triples, in file order."""
    block = "\n aaaa 123 main/binary-amd64/Packages\n bbbb 7 main/i18n/Translation-en\n"

    assert parse_hash_block(block) == [
        ("aaaa", "123", "main/binary-amd64/Packages"),
        ("bbbb", "7", "main/i18n/Translation-en"),
    ]


def test_parse_hash_block_tolerates_column_padding() -> None:
    """`Release.serialize` right-aligns the size column; the split ignores runs."""
    block = "\n aaaa              123 Packages\n"

    assert parse_hash_block(block) == [("aaaa", "123", "Packages")]


def test_parse_hash_block_drops_a_trailing_partial_run() -> None:
    """A truncated final line is ignored rather than raising, as callers always did."""
    assert parse_hash_block("aaaa 1 x.deb bbbb 2") == [("aaaa", "1", "x.deb")]


def test_parse_hash_block_empty_text_yields_nothing() -> None:
    assert parse_hash_block("") == []
    assert parse_hash_block("   \n  ") == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("12", 12),
        ("0", 0),
        ("9" * 20, int("9" * 20)),
        ("12kB", None),
        ("\u0661\u0662", None),
        ("", None),
        (" 1", None),
        ("9" * 21, None),
        ("9" * 5000, None),
    ],
    ids=[
        "digits",
        "zero",
        "max-digits",
        "suffix",
        "non-ascii-digits",
        "empty",
        "padded",
        "past-max-digits",
        "past-int-conversion-limit",
    ],
)
def test_parse_size_reads_only_ascii_digits(value: str, expected: int | None) -> None:
    assert parse_size(value) == expected


@pytest.mark.parametrize(
    ("sizes", "expected"),
    [(["5", "9"], 9), ([], None), (["9", "2OO"], None), (["9", None], None)],
    ids=["largest", "no-record", "malformed", "missing"],
)
def test_largest_recorded_size_is_lifted_by_a_record_without_a_usable_size(
    sizes: list[str | None], expected: int | None
) -> None:
    """Any record may verify the object, so one without a usable `Size` leaves no cap."""
    records = [
        {"SHA256": "aa"} if size is None else {"SHA256": "aa", "Size": size} for size in sizes
    ]
    assert largest_recorded_size(records) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [("a", 42), ("b", None), ("missing", None)],
    ids=["recorded", "malformed", "unlisted"],
)
def test_recorded_size_reads_the_size_the_table_records(
    filename: str, expected: int | None
) -> None:
    table = HexDigests()
    table.update_digests("a", {"SHA256": "aa", "Size": "42"})
    table.update_digests("b", {"SHA256": "bb", "Size": "4x"})
    assert table.recorded_size(filename) == expected


# --- has_sha -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"MD5Sum": "a"}, False),
        ({}, False),
        ({"sha256": "a"}, False),
        ({"SHA1": "a"}, True),
        ({"SHA256": "a", "Size": 3}, True),
        ({"MD5Sum": "a", "SHA512": "b"}, True),
    ],
    ids=["md5-only", "empty", "lowercase-key", "sha1", "sha256-with-size", "md5-and-sha512"],
)
def test_has_sha_needs_an_algorithm_comparison_keeps(
    record: dict[str, object], expected: bool
) -> None:
    assert has_sha(record) is expected


# --- refuse_past_recorded_size ---------------------------------------------------------------


def test_refuse_past_recorded_size_names_a_capped_refusal_a_checksum_failure() -> None:
    with (
        pytest.raises(ChecksumException, match=r"'p\.deb' is larger than the 7 bytes recorded"),
        refuse_past_recorded_size("p.deb", 7),
    ):
        raise StorageTooLargeException("too large")


def test_refuse_past_recorded_size_lets_a_storage_failure_through() -> None:
    """A transport failure stays retryable; only the cap contradicts the record."""
    with pytest.raises(StorageException, match="down"), refuse_past_recorded_size("p.deb", 7):
        raise StorageException("down")


@pytest.mark.parametrize(
    ("sizes", "contradicted"),
    [
        (["5"], False),
        (["6"], True),
        (["6", "5"], False),
        (["6", "7"], True),
        (["6", "x"], False),
        ([None], False),
        ([], False),
    ],
    ids=["match", "other", "one-matches", "none-matches", "malformed", "absent", "no-record"],
)
def test_contradicts_size_needs_every_record_to_name_another_size(
    sizes: list[str | None], contradicted: bool
) -> None:
    records = [{} if size is None else {"Size": size} for size in sizes]
    assert contradicts_size(records, 5) is contradicted
