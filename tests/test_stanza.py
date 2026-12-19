"""Coverage for `debkit.repo.stanza`."""

from __future__ import annotations

import pytest

from debkit.repo import stanza
from debkit.repo.stanza import FieldMap, fold_name, parse_stanza, repeated_names


@pytest.mark.parametrize(
    "separator",
    ["\n\n", "\n\n\n", "\n\n\n\n", "\r\n\r\n"],
    ids=["one-blank", "two-blank", "three-blank", "crlf-blank"],
)
def test_parse_stanza_reads_the_first_paragraph_and_reports_another(separator: str) -> None:
    """A blank-line run of any length ends the paragraph, as apt and dpkg read it."""
    parsed, more_paragraphs, unreadable = parse_stanza(f"A: 1{separator}B: 2\n")

    assert dict(parsed.items()) == {"A": "1"}
    assert more_paragraphs
    assert not unreadable


def test_parse_stanza_ignores_leading_and_trailing_blank_lines() -> None:
    """A blank line before the first or after the last field is no paragraph break."""
    parsed, more_paragraphs, _ = parse_stanza("\n\nA: 1\nB: 2\n\n\n")

    assert dict(parsed.items()) == {"A": "1", "B": "2"}
    assert not more_paragraphs


@pytest.mark.parametrize("line", [" ", "\t"], ids=["space", "tab"])
def test_parse_stanza_reads_a_whitespace_line_as_a_continuation(line: str) -> None:
    """A line of only spaces or tabs continues the field before it, as apt reads it."""
    parsed, more_paragraphs, unreadable = parse_stanza(f"Description: x\n{line}\n more\nB: 2\n")

    assert parsed["B"] == "2"
    assert "more" in parsed["Description"]
    assert not more_paragraphs
    assert not unreadable


def test_parse_stanza_reads_crlf_line_ends() -> None:
    parsed, more_paragraphs, unreadable = parse_stanza("A: 1\r\nB: 2\r\n")

    assert dict(parsed.items()) == {"A": "1", "B": "2"}
    assert not more_paragraphs
    assert not unreadable


@pytest.mark.parametrize(
    "text",
    ["A: 1\nnocolon\nB: 2\n", "A: 1\nB : 2\nC: 3\n", "Format: 1.8\r\rArchitecture: source\n"],
    ids=["no-colon", "space-before-colon", "bare-cr-blank"],
)
def test_parse_stanza_reports_a_line_that_hides_the_fields_after_it(text: str) -> None:
    """The email parser stops at a line it cannot read as a field and drops the rest."""
    _, more_paragraphs, unreadable = parse_stanza(text)

    assert unreadable
    assert not more_paragraphs


def test_parse_stanza_reads_empty_input_as_no_fields() -> None:
    parsed, more_paragraphs, unreadable = parse_stanza("")

    assert dict(parsed.items()) == {}
    assert not more_paragraphs
    assert not unreadable


def test_field_map_reads_a_name_in_any_case() -> None:
    """apt and dpkg read `filename:` as `Filename:`, Debian Policy 5.1."""
    fields = FieldMap({"Filename": "pool/a.deb"})

    assert fields["filename"] == "pool/a.deb"
    assert fields.get("FILENAME") == "pool/a.deb"
    assert "fileName" in fields


def test_field_map_keeps_the_first_spelling_and_the_last_value() -> None:
    """A later spelling replaces the value: a stanza never holds two fields for one name."""
    fields = FieldMap([("Filename", "safe"), ("Size", "9")])
    fields["filename"] = "evil"
    fields.update({"SIZE": "1"})

    assert list(fields.items()) == [("Filename", "evil"), ("Size", "1")]


def test_field_map_deletes_a_name_in_any_case() -> None:
    fields = FieldMap({"Components": "main"})
    del fields["components"]

    assert "Components" not in fields
    with pytest.raises(KeyError):
        del fields["Components"]


def test_field_map_misses_an_absent_name() -> None:
    fields = FieldMap({"Package": "foo"})

    assert "Version" not in fields
    assert 1 not in fields  # type: ignore[comparison-overlap]
    with pytest.raises(KeyError):
        fields["Version"]


def test_field_map_folds_only_ascii_letters() -> None:
    """apt's `strncasecmp` folds ASCII letters only; `str.lower()` maps the Kelvin sign to `k`."""
    fields = FieldMap({"Package": "foo", "Pack\u00e9": "bar"})

    assert "Pac\u212aage" not in fields
    assert fields["PACK\u00e9"] == "bar"
    assert fold_name("Pac\u212aage") == "pac\u212aage"
    assert fold_name("PACK\u00c9") == "pack\u00c9"


def test_field_map_equals_a_dict_with_the_same_spellings() -> None:
    assert FieldMap([("a", "1"), ("A", "2")]) == {"a": "2"}
    assert FieldMap({"a": "1"}) != {"A": "1"}


def test_field_maps_share_one_stored_name_across_stanzas() -> None:
    """A mirror repeats a few names in every stanza; each map stores the shared string."""
    first = FieldMap({"".join(["Pack", "age"]): "a"})
    second = FieldMap({"".join(["Pack", "age"]): "b"})

    assert next(iter(first)) is next(iter(second))


def test_field_map_name_cache_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unique names from a hostile index cannot grow the shared-name cache past its limit."""
    monkeypatch.setattr(stanza, "_NAMES", {})
    monkeypatch.setattr(stanza, "_NAMES_MAX", 4)
    fields = FieldMap((f"X-{i}", "1") for i in range(10))

    assert len(stanza._NAMES) <= 4
    assert len(fields) == 10
    assert fields["x-0"] == fields["x-9"] == "1"


def test_field_map_name_cache_keeps_only_stored_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup or a repeat check on remote names leaves the shared-name cache as it was."""
    monkeypatch.setattr(stanza, "_NAMES", {})
    fields = FieldMap({"Package": "foo"})
    _ = "Version" in fields, fields.get("Homepage"), repeated_names(["X-1", "x-1"])

    assert list(stanza._NAMES) == ["Package"]


@pytest.mark.parametrize(("extra", "kept"), [(0, True), (1, False)], ids=["at-limit", "over"])
def test_field_map_name_cache_skips_a_long_name(
    extra: int, kept: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long hostile name is stored and read, but not kept after its stanza is gone."""
    monkeypatch.setattr(stanza, "_NAMES", {})
    name = "X" * (stanza._SHARED_NAME_MAX + extra)
    fields = FieldMap({name: "1"})

    assert fields[name.lower()] == "1"
    assert (name in stanza._NAMES) is kept


def test_repeated_names_compares_without_case() -> None:
    assert repeated_names(["B", "a", "A", "b", "c"]) == ["a", "b"]
    assert repeated_names(["Package", "Pac\u212aage"]) == []
