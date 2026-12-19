"""Unit tests for ``Package`` (TESTING.md § 7a).

Covers: mandatory-field validation, newline detection, Filename normalisation,
and the PackageException string-representation regression fix.
"""

from __future__ import annotations

import pytest

from debkit._escape import BRIEF_MAX
from debkit.repo.package import Package, PackageException


@pytest.mark.parametrize(
    ("stanza", "message"),
    [
        ("Package: foo\nSize: 1\n", "mandatory field 'Filename' is missing (Package: 'foo')"),
        ("Filename: pool/a.deb\nSize: 1\n", "mandatory field 'Package' is missing (Package: None)"),
    ],
    ids=["named-package", "no-package-field"],
)
def test_package_parse_missing_mandatory_raises(stanza: str, message: str) -> None:
    with pytest.raises(PackageException) as caught:
        Package().parse(stanza)
    assert str(caught.value) == f"Package: {message}"


@pytest.mark.parametrize("filename", ["pool/main/./foo.deb", "pool/main/foo.deb"])
def test_package_parse_normalises_the_filename(filename: str) -> None:
    pkg = Package()
    pkg.parse(f"Package: foo\nFilename: {filename}\nSize: 1\n")
    assert pkg.fields["Filename"] == "pool/main/foo.deb"


def test_package_exception_message_no_self_leak() -> None:
    """Regression: ``__init__(self, ...)`` used to leak the instance into args."""
    exc = PackageException("boom")
    assert str(exc) == "Package: boom"


_STANZA = (
    "Package: foo\n"
    "Maintainer: Jöhn Dœ <j@example.invalid>\n"
    "Conffiles:\n"
    " /etc/foo.conf 0123456789abcdef0123456789abcdef\n"
    " /etc/bar.conf fedcba9876543210fedcba9876543210\n"
    "Description: short synopsis\n"
    " line one.\n"
    " .\n"
    " para two.\n"
    "Filename: pool/main/f/foo/foo_1.0_amd64.deb\n"
    "Size: 1\n"
)


def test_package_parse_serialize_keeps_multiline_and_utf8_values() -> None:
    """Regression: the email-based serializer folded, MIME-encoded, and rewrapped values."""
    pkg = Package()
    pkg.parse(_STANZA)
    assert pkg.fields["Description"] == "short synopsis\n line one.\n .\n para two."
    assert pkg.serialize() == _STANZA + "\n"


def test_package_parse_newline_in_single_line_field_raises() -> None:
    pkg = Package()
    with pytest.raises(PackageException, match="newline in field: Size"):
        pkg.parse("Package: foo\nFilename: pool/main/foo.deb\nSize:\n 1\n 2\n")


def test_package_equality_compares_the_fields() -> None:
    a, b = Package(), Package()
    a.parse(_STANZA)
    b.parse(_STANZA)
    assert a == b
    b.fields["Size"] = "2"
    assert a != b


def test_package_equality_with_another_type_is_false() -> None:
    """Regression: comparing with a non-Package raised, so `pkg in [None]` failed."""
    pkg = Package()
    pkg.parse(_STANZA)
    assert pkg != None  # noqa: E711
    assert pkg not in [None, 1]


def test_package_get_filename_returns_the_filename() -> None:
    pkg = Package()
    pkg.set_filename("pool/main/f/foo/foo_1.0_amd64.deb")
    assert pkg.get_filename() == "pool/main/f/foo/foo_1.0_amd64.deb"


@pytest.mark.parametrize("fields", [{}, {"Filename": ""}], ids=["missing", "empty"])
def test_package_get_filename_without_a_filename_raises(fields: dict[str, str]) -> None:
    with pytest.raises(PackageException, match="filename is empty"):
        Package(fields=fields).get_filename()


def test_set_filename_refuses_an_empty_filename() -> None:
    with pytest.raises(PackageException, match="filename is empty"):
        Package(fields={"Filename": "pool/x.deb", "Size": "1"}).set_filename("")


def test_package_parse_quotes_a_newline_field_cut_to_the_brief_limit() -> None:
    """An index stanza is remote input, so its message quotes the value cut → STYLE.md#logging."""
    tail = "2" * 200
    # the folded value the parser reads: a blank first line, then each continuation
    value = f"\n 1\n {tail}"
    pkg = Package()
    with pytest.raises(PackageException) as excinfo:
        pkg.parse(f"Package: foo\nFilename: pool/main/foo.deb\nSize:{value}\n")
    assert f"...(+{len(value) - BRIEF_MAX} chars)" in str(excinfo.value)
    assert tail not in str(excinfo.value)


def test_package_parse_reads_mandatory_fields_in_any_case() -> None:
    """apt reads `filename:` as `Filename:` -> VALIDATION.md#field-names."""
    pkg = Package()

    assert (
        pkg.parse("package: foo\nfilename: pool/main/./foo.deb\nSIZE: 1\n") == "pool/main/foo.deb"
    )
    assert pkg.get_filename() == "pool/main/foo.deb"
    assert pkg.serialize() == "package: foo\nfilename: pool/main/foo.deb\nSIZE: 1\n\n"


def test_package_serialize_writes_one_field_per_name() -> None:
    """Two spellings in a plain dict let Deb822 publish the later one's value."""
    pkg = Package(fields={"Filename": "", "Size": "0"})
    pkg.parse("Package: foo\nfilename: pool/evil.deb\nsize: 1\n", controls_only=True)
    pkg.set_filename("pool/main/f/foo/foo_1.deb")
    pkg.set_digests({"Size": "99"})

    assert pkg.serialize() == "Filename: pool/main/f/foo/foo_1.deb\nSize: 99\nPackage: foo\n\n"


def test_package_copies_the_callers_fields() -> None:
    seed = {"Package": "foo"}
    pkg = Package(fields=seed)
    pkg.fields["Version"] = "1"

    assert seed == {"Package": "foo"}


def test_package_dump_is_a_copy() -> None:
    pkg = Package(fields={"Package": "foo"})
    dumped = pkg.dump()
    dumped["Package"] = "bar"

    assert type(dumped) is dict
    assert pkg.fields["Package"] == "foo"
