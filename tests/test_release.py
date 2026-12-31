"""Coverage for `debkit.repo.release`."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from debian.deb822 import Deb822
from helpers.factories import capped_get, make_clearsigned, make_storage_mock
from helpers.storage import http_error
from txstore import StorageException, StorageFS, StorageHTTPStatusException, calc_digests

from debkit._escape import quote_brief
from debkit.repo import release as release_module
from debkit.repo.gnupg import GnuPG, GPGVerifyException, cleartext_body
from debkit.repo.hashes import ChecksumException, HexDigests
from debkit.repo.index_selection import MAX_COMPONENT_SEGMENTS
from debkit.repo.params import RepoParams
from debkit.repo.release import (
    ROOT_RELEASE_KEYS,
    DroppedToken,
    DropReason,
    IndexEntry,
    Release,
    ReleaseFreshnessException,
    ReleaseNotFoundException,
    ReleaseReadException,
    ReleaseTokens,
    ReleaseWriteException,
    RootRelease,
    SignatureMode,
    parse_release_date,
)


def _params(verify_gpg: bool = False, verify_digests: bool = False) -> RepoParams:
    p = RepoParams(
        dist="bookworm", components=["main"], verify_gpg=verify_gpg, verify_digests=verify_digests
    )
    return p


def _release_blob() -> bytes:
    return (
        b"Origin: example\n"
        b"Label: example\n"
        b"Codename: bookworm\n"
        b"Components: main\n"
        b"SHA256:\n"
        b" deadbeef        16 main/binary-amd64/Packages\n"
    )


def test_parse_round_trip_preserves_digests_and_fields() -> None:
    storage = MagicMock()
    r = Release(storage, _params())
    r.parse(_release_blob())

    assert r.fields["Codename"] == "bookworm"
    assert "SHA256" in r.hashfuns
    assert r.digests["main/binary-amd64/Packages"]["SHA256"] == "deadbeef"


def test_parse_serialize_round_trip() -> None:
    storage = MagicMock()
    r = Release(storage, _params())
    r.parse(_release_blob())
    out = r.serialize()
    assert "Codename: bookworm" in out
    assert "SHA256:" in out
    assert "main/binary-amd64/Packages" in out


def test_serialize_writes_folded_and_non_ascii_values_verbatim() -> None:
    """Regression: the email header writer refused a line break and MIME-encoded `Café`."""
    blob = (
        "Origin: Café\nDate: Sat, 07 Sep 2024 10:00:00 UTC\nDescription: line one\n line two\n"
        "Architectures: amd64\n arm64\nSHA256:\n aa 1 main/binary-amd64/Packages\n"
    ).encode()
    r = Release(make_storage_mock(), _params())
    r.parse(blob)

    out = r.serialize()

    assert "Origin: Café\n" in out
    assert "Date: Sat, 07 Sep 2024 10:00:00 UTC\n" in out
    assert "Description: line one\n line two\n" in out
    again = Release(make_storage_mock(), _params())
    again.parse(out.encode())
    assert again.fields == r.fields
    assert again.digests == r.digests


@pytest.mark.parametrize("blank", [" ", "\t", "  \t"], ids=["space", "tab", "mixed"])
def test_serialize_writes_a_blank_continuation_line_as_a_dot(blank: str) -> None:
    """A deb822 reader ended the stanza at the blank line and lost the hash blocks."""
    blob = (
        f"Origin: x\nDescription: line one\n{blank}\n line three\nSuite: s\n"
        "SHA256:\n aa 1 main/binary-amd64/Packages\n"
    ).encode()
    r = Release(make_storage_mock(), _params())
    r.parse(blob)

    out = r.serialize()

    assert "Description: line one\n .\n line three\n" in out
    (stanza,) = Deb822.iter_paragraphs(out)
    assert stanza["Suite"] == "s"
    assert "SHA256" in stanza


def test_serialize_twice_keeps_a_long_value_on_one_line() -> None:
    """A value past the old 160-column fold came back multi-line and broke the next save."""
    components = " ".join(f"component{n}" for n in range(30))
    r = Release(make_storage_mock(), _params())
    r.parse(f"Components: {components}\n".encode())

    again = Release(make_storage_mock(), _params())
    again.parse(r.serialize().encode())

    assert again.serialize() == f"Components: {components}"


def test_parse_again_replaces_the_digest_block() -> None:
    """A reload is a new manifest: a key or algorithm the new file drops must not survive."""
    r = Release(make_storage_mock(), _params())
    r.parse(
        b"Components: main\n"
        b"SHA1:\n 1111 16 main/binary-amd64/Packages\n"
        b"SHA256:\n aaaa 16 main/binary-amd64/Packages\n bbbb 8 main/i18n/Translation-en\n"
    )

    r.parse(b"Components: main\nSHA256:\n cccc 16 main/binary-amd64/Packages\n")

    assert r.digests == {"main/binary-amd64/Packages": {"Size": "16", "SHA256": "cccc"}}
    assert r.hashfuns == ["SHA256"]


def test_parse_keeps_the_last_of_duplicate_fields() -> None:
    r = Release(make_storage_mock(), _params())
    r.parse(b"Origin: first\nCodename: bookworm\nOrigin: last\n")
    assert dict(r.fields) == {"Origin": "last", "Codename": "bookworm"}


def test_parse_keeps_the_last_of_duplicate_fields_in_another_case() -> None:
    """apt compares names without case and keeps the last -> VALIDATION.md#repeated-fields."""
    r = Release(make_storage_mock(), _params())
    r.parse(b"Origin: first\nCodename: bookworm\norigin: last\n")
    assert dict(r.fields) == {"Origin": "last", "Codename": "bookworm"}
    assert r.serialize() == "Origin: last\nCodename: bookworm"


def test_parse_reads_lowercase_selection_fields() -> None:
    """A lowercase `components:` was ignored, so the root fell back to the flat slot."""
    r = RootRelease(make_storage_mock(), _params())
    r.parse(b"Origin: example\ncomponents: main contrib\narchitectures: amd64\narm64\n")

    assert r.component_tokens() == ReleaseTokens("Components", ["main", "contrib"], [])
    assert r.arch_tokens().kept == ["amd64", "arm64"]


def test_parse_reads_a_lowercase_hash_block_and_writes_it_in_txstore_spelling() -> None:
    """A `sha256:` block stayed an opaque field: no digests and no listed indices."""
    blob = (
        b"Origin: example\n"
        b"Components: main\n"
        b"sha256:\n"
        b"stray\n"  # a bare token inside the block is dropped, whatever the name's case
        b" aaaa             8 main/binary-amd64/Packages\n"
    )
    r = Release(make_storage_mock(), _params())
    r.parse(blob)

    assert r.hashfuns == ["SHA256"]
    assert r.digests == {"main/binary-amd64/Packages": {"Size": "8", "SHA256": "aaaa"}}
    assert "sha256" not in r.fields
    assert "\nSHA256:\n aaaa " in r.serialize()
    assert "sha256:" not in r.serialize()


def test_dump_returns_a_copy_of_the_fields() -> None:
    r = Release(make_storage_mock(), _params())
    r.parse(_release_blob())
    data = r.dump()["data"]
    data["Origin"] = "changed"

    assert type(data) is dict
    assert r.fields["Origin"] == "example"


def test_reset_clears_the_digest_block() -> None:
    """A reset target records nothing, so no stale digest can settle a sync decision."""
    r = Release(make_storage_mock(), _params())
    r.parse(_release_blob())

    r.reset()

    assert r.digests == {}


def test_load_missing_files_raises_not_found() -> None:
    """The one read failure `insert` may answer by setting up a new repository."""
    storage = MagicMock()
    storage.exists.return_value = False
    r = RootRelease(storage, _params())
    with pytest.raises(ReleaseNotFoundException):
        r.load()


def test_load_checksum_mismatch_raises() -> None:
    storage = MagicMock()
    # The root Release lists the per-arch Release; storage returns a blob with a bad digest.
    storage.exists.side_effect = lambda path: True
    storage.get.return_value = b"Origin: x\nSHA256:\n deadbeef 1 nested\n"

    root_release = RootRelease(storage, _params(verify_digests=True))
    root_release.digests["main/binary-amd64/Release"] = {"SHA256": "ffffff", "Size": "1"}

    sub = Release(storage, _params(verify_digests=True))
    with pytest.raises(ChecksumException):
        sub.load_component("main", "amd64", root_release=root_release)


def test_setup_initializes_root_release() -> None:
    r = RootRelease(make_storage_mock(), _params())
    r.setup(fields={"Origin": "test", "Codename": "bookworm"})
    assert r.modified is True
    assert r.filename == "dists/bookworm/Release"
    assert r.hashfuns  # populated by setup


def test_is_empty_true_after_construction() -> None:
    r = Release(make_storage_mock(), _params())
    assert r.is_empty() is True


@pytest.mark.parametrize(
    ("exc", "prefix"),
    [
        (ReleaseReadException("x"), "Release read: "),
        (ReleaseNotFoundException("x"), "Release read: "),
        (ReleaseWriteException("x"), "Release write: "),
        (ReleaseFreshnessException("x"), "Release freshness: "),
    ],
)
def test_release_exceptions_name_their_failure_in_the_message(exc: Exception, prefix: str) -> None:
    """The CLI logs the message only, so the prefix is what tells a read from a write failure."""
    assert str(exc) == f"{prefix}x"


def test_save_no_op_when_not_modified() -> None:
    storage = MagicMock()
    r = Release(storage, _params())
    r.filename = "dists/bookworm/Release"
    assert r.save() is None
    storage.put.assert_not_called()


def test_load_of_a_root_with_a_digest_block_is_not_modified(tmp_path: Path) -> None:
    """Regression: parsing the digest block marked a fresh load modified, so save rewrote it."""
    storage = StorageFS(str(tmp_path))
    storage.put("dists/bookworm/Release", _release_blob())
    r = RootRelease(storage, _params())

    r.load()

    assert r.digests
    assert r.modified is False
    assert r.save() is None


def test_load_logs_only_the_identifying_fields_each_shortened(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression: a load logged every field whole, and a Release may hold any number of them,
    each megabytes long."""
    origin = "O" * 1_000
    sub = f"Origin: {origin}\nComponent: main\nArchitecture: amd64\n".encode()
    digest = calc_digests(sub)["SHA256"]
    root = (
        f"Origin: {origin}\nSuite: stable\nCodename: bookworm\nComponents: main\n"
        f"Date: Thu, 01 Oct 2026 00:00:00 UTC\nDescription: hidden description\n"
        f"SHA256:\n {digest} {len(sub)} main/binary-amd64/Release\n"
    ).encode()
    storage = StorageFS(str(tmp_path))
    storage.put("dists/bookworm/Release", root)
    storage.put("dists/bookworm/main/binary-amd64/Release", sub)
    params = _params(verify_digests=True)
    root_release = RootRelease(storage, params)

    with caplog.at_level(logging.INFO):
        root_release.load()
        assert Release(storage, params).load_component("main", "amd64", root_release) is True

    shortened = f"Origin='{origin[:80]}'...(+{len(origin) - 80} chars)"
    assert (
        f"Repo: Storage=fs Release: {shortened} Suite='stable' Codename='bookworm' "
        "Date='Thu, 01 Oct 2026 00:00:00 UTC' Components='main'" in caplog.text
    )
    assert (
        f"Component='main' Storage=fs Release: {shortened} Component='main' Architecture='amd64'"
        in caplog.text
    )
    for absent in ("SHA256", digest, "hidden description", "Version=", origin[:81]):
        assert absent not in caplog.text


def test_only_a_root_release_loads_signs_and_floors_at_the_root_paths() -> None:
    """A per-component Release has no root API to misuse."""
    for name in ("load", "setup", "check_fresh_against", "signature_mode", "gpg"):
        assert not hasattr(Release, name), name


@pytest.mark.parametrize("root", [True, False], ids=["root", "component"])
def test_reset_restores_a_fresh_release_of_the_same_kind(root: bool) -> None:
    """The kind is the class: a reset clears the content, never the kind."""
    kind = RootRelease if root else Release
    fresh = kind(MagicMock(), _params())
    r = kind(fresh.storage, fresh.params)
    if isinstance(r, RootRelease):
        r.setup(fields={"Origin": "test"})
    else:
        r.setup_component("main", "amd64")

    r.reset()

    shared = {"storage", "params", "gpg"}
    assert {k: v for k, v in vars(r).items() if k not in shared} == {
        k: v for k, v in vars(fresh).items() if k not in shared
    }
    assert r.save() is None


_ROOT = "dists/bookworm"


def test_save_unsigned_removes_the_stale_root_signatures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Both sign the old content, so apt would read a hash mismatch or a bad signature."""
    storage = StorageFS(str(tmp_path))
    for name in ("Release", "Release.gpg", "InRelease"):
        storage.put(f"{_ROOT}/{name}", b"Origin: old\n")
    r = RootRelease(storage, _params(), gpg=None)
    r.load()
    r.fields["Origin"] = "new"
    r.modified = True

    with caplog.at_level(logging.WARNING):
        digests = r.save()

    assert not storage.exists(f"{_ROOT}/InRelease")
    assert not storage.exists(f"{_ROOT}/Release.gpg")
    assert storage.get(f"{_ROOT}/Release") == b"Origin: new"
    assert digests == calc_digests(b"Origin: new")
    assert r.found_indices_files == [f"{_ROOT}/Release"]
    assert sum("removed stale signature" in rec.message for rec in caplog.records) == 2


def test_save_refuses_a_root_read_with_verification_on_and_no_gnupg(tmp_path: Path) -> None:
    """The sync target's mode: an unsigned save would drop the signatures it read."""
    storage = StorageFS(str(tmp_path))
    for name in ("Release", "Release.gpg"):
        storage.put(f"{_ROOT}/{name}", b"Origin: old\n")
    r = RootRelease(storage, _params(verify_gpg=True), gpg=None)
    r.load()
    r.fields["Origin"] = "new"
    r.modified = True

    with pytest.raises(ReleaseWriteException, match="refusing to save it unsigned"):
        r.save()

    assert storage.get(f"{_ROOT}/Release") == b"Origin: old\n"
    assert storage.exists(f"{_ROOT}/Release.gpg")


@pytest.mark.parametrize(
    ("verify_gpg", "gpg", "mode"),
    [
        (True, MagicMock(), SignatureMode.VERIFY_AND_SIGN),
        (True, None, SignatureMode.READ_SIGNED_UNVERIFIED),
        (False, MagicMock(), SignatureMode.OFF),
        (False, None, SignatureMode.OFF),
    ],
    ids=["verify", "sync-target", "skip-verify-gpg", "skip-verify"],
)
def test_signature_mode_combines_the_gpg_switch_and_the_gnupg(
    verify_gpg: bool, gpg: MagicMock | None, mode: SignatureMode
) -> None:
    r = RootRelease(make_storage_mock(), _params(verify_gpg=verify_gpg), gpg=gpg)

    assert r.signature_mode is mode


def test_save_unsigned_without_signatures_only_writes_the_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    storage = StorageFS(str(tmp_path))
    r = RootRelease(storage, _params())
    r.setup(fields={"Origin": "test"})

    with caplog.at_level(logging.WARNING):
        digests = r.save()

    assert digests == calc_digests(storage.get(f"{_ROOT}/Release"))
    assert "removed stale signature" not in caplog.text


def _signing_gpg(inline: bytes = b"inline", detached: bytes = b"detached") -> MagicMock:
    gpg = MagicMock()
    gpg.sign.side_effect = lambda data, detach=False: detached if detach else inline
    return gpg


def test_save_signed_keeps_and_rewrites_the_root_signatures() -> None:
    storage = MagicMock()
    gpg = _signing_gpg()
    r = RootRelease(storage, _params(verify_gpg=True), gpg=gpg)
    r.setup(fields={"Origin": "test"})

    digests = r.save()

    storage.delete.assert_not_called()
    written = {call.args[0]: call.args[1] for call in storage.put.call_args_list}
    assert list(written) == [f"{_ROOT}/Release", f"{_ROOT}/InRelease", f"{_ROOT}/Release.gpg"]
    body = written[f"{_ROOT}/Release"]
    assert written[f"{_ROOT}/InRelease"] == b"inline"
    assert written[f"{_ROOT}/Release.gpg"] == b"detached"
    assert digests == calc_digests(body)
    assert [call.args[0] for call in gpg.sign.call_args_list] == [body, body]


@pytest.mark.parametrize(
    ("source", "root"),
    [("fs:///r ReleaseCandidate main", "dists/ReleaseCandidate"), ("fs:///r Release1", "Release1")],
    ids=["componented", "flat"],
)
def test_save_signed_names_the_signatures_by_layout_not_by_dist(source: str, root: str) -> None:
    """Regression: a substitution of every `Release` in the path renamed the dist too."""
    params = RepoParams(verify_gpg=True)
    params.from_deb_source(source)
    storage = MagicMock()
    r = RootRelease(storage, params, gpg=_signing_gpg())
    r.setup(fields={"Origin": "test"})

    r.save()

    written = [call.args[0] for call in storage.put.call_args_list]
    assert written == [f"{root}/Release", f"{root}/InRelease", f"{root}/Release.gpg"]


def _inrelease_only_root(tmp_path: Path, params: RepoParams, gpg: MagicMock | None) -> RootRelease:
    storage = StorageFS(str(tmp_path))
    storage.put(f"{_ROOT}/InRelease", make_clearsigned(b"Origin: inline\nSuite: bookworm\n"))
    r = RootRelease(storage, params, gpg=gpg)
    r.load()
    r.fields["Origin"] = "new"
    r.modified = True
    return r


def test_save_unsigned_of_an_inrelease_loaded_root_writes_the_release(tmp_path: Path) -> None:
    """Regression: the save wrote the unsigned body into `InRelease` and no `Release`."""
    r = _inrelease_only_root(tmp_path, _params(), gpg=None)

    r.save()

    assert (tmp_path / _ROOT / "Release").read_bytes().startswith(b"Origin: new")
    assert not (tmp_path / _ROOT / "InRelease").exists()


def test_save_signed_of_an_inrelease_loaded_root_writes_every_root_file(tmp_path: Path) -> None:
    """Regression: the save signed into `InInRelease` and `InRelease.gpg`."""
    r = _inrelease_only_root(tmp_path, _params(verify_gpg=True), gpg=_accepting_gpg())
    r.gpg = _signing_gpg()

    r.save()

    names = sorted(path.name for path in (tmp_path / _ROOT).iterdir())
    assert names == ["InRelease", "Release", "Release.gpg"]
    assert (tmp_path / _ROOT / "InRelease").read_bytes() == b"inline"


def test_save_refuses_an_empty_inline_signature_before_writing_inrelease() -> None:
    """`GnuPG.sign` returns an empty signature when signing fails, e.g. on a wrong passphrase."""
    storage = MagicMock()
    r = RootRelease(storage, _params(verify_gpg=True), gpg=_signing_gpg(inline=b""))
    r.setup(fields={"Origin": "test"})

    with pytest.raises(ReleaseWriteException, match="GnuPG sign error"):
        r.save()

    assert [call.args[0] for call in storage.put.call_args_list] == [f"{_ROOT}/Release"]


def test_save_refuses_to_sign_text_that_would_not_verify() -> None:
    """Regression: a merge of hundreds of components saved a Release no later load accepted."""
    storage = MagicMock()
    with patch("debkit.repo.gnupg.gnupg.GPG"):
        gpg = GnuPG(".gnupg", "trustedkeys.gpg", None)
    r = RootRelease(storage, _params(verify_gpg=True), gpg=gpg)
    r.setup(fields={"Origin": "test"})
    r.merge_components([f"component-{number:04}" for number in range(1_500)])

    with pytest.raises(ReleaseWriteException, match="root Release: it has a line longer than"):
        r.save()

    assert [call.args[0] for call in storage.put.call_args_list] == [f"{_ROOT}/Release"]


def test_save_refuses_an_empty_detached_signature() -> None:
    storage = MagicMock()
    r = RootRelease(storage, _params(verify_gpg=True), gpg=_signing_gpg(detached=b""))
    r.setup(fields={"Origin": "test"})

    with pytest.raises(ReleaseWriteException, match="GnuPG sign error"):
        r.save()

    written = [call.args[0] for call in storage.put.call_args_list]
    assert written == [f"{_ROOT}/Release", f"{_ROOT}/InRelease"]


def test_save_of_a_component_release_leaves_the_root_signatures() -> None:
    storage = MagicMock()
    r = Release(storage, _params())
    r.setup_component("main", "amd64")

    r.save()

    storage.delete.assert_not_called()


def test_parse_falls_back_to_latin_1_for_a_non_utf_8_release() -> None:
    r = Release(make_storage_mock(), _params())

    r.parse(b"Origin: Caf\xe9\nSuite: bookworm\n")

    assert r.fields["Origin"] == "Café"
    assert r.fields["Suite"] == "bookworm"


@pytest.mark.parametrize(
    "separator", [b"\n\n", b"\n\n\n", b"\r\n\r\n"], ids=["one-blank", "blank-run", "crlf-blank"]
)
def test_parse_reads_the_first_paragraph_as_apt_does(
    separator: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """A second paragraph overrode `Valid-Until` and the digest block apt reads from the
    first, so freshness and the index set disagreed with the mirror's clients."""
    blob = (
        b"Origin: x\nValid-Until: Fri, 01 Oct 2100 00:00:00 UTC\n"
        b"SHA256:\n cccc 16 main/binary-amd64/Packages\n"
        + separator
        + b"Valid-Until: Thu, 01 Jan 1970 00:00:00 UTC\nSHA256:\n dddd 9 evil/Packages\n"
    )
    r = Release(make_storage_mock(), _params())

    r.parse(blob)

    assert r.fields["Valid-Until"] == "Fri, 01 Oct 2100 00:00:00 UTC"
    assert r.digests == {"main/binary-amd64/Packages": {"Size": "16", "SHA256": "cccc"}}
    assert "more than one paragraph" in caplog.text


@pytest.mark.parametrize("name", [b"Architectures", b"architectures"])
def test_parse_does_not_repair_a_continuation_across_an_empty_line(
    name: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """A bare token after the empty line joined the second paragraph to the first, so its
    `Valid-Until` and digest block overrode the ones apt reads."""
    blob = (
        b"Origin: x\nValid-Until: Fri, 01 Oct 2100 00:00:00 UTC\n"
        b"SHA256:\n cccc 16 main/binary-amd64/Packages\n" + name + b": amd64\n\narm64\n"
        b"Valid-Until: Thu, 01 Jan 1970 00:00:00 UTC\nSHA256:\n dddd 9 evil/Packages\n"
    )
    r = Release(make_storage_mock(), _params())

    r.parse(blob)

    assert r.fields["Valid-Until"] == "Fri, 01 Oct 2100 00:00:00 UTC"
    assert r.fields["Architectures"] == "amd64"
    assert r.digests == {"main/binary-amd64/Packages": {"Size": "16", "SHA256": "cccc"}}
    assert "more than one paragraph" in caplog.text


@pytest.mark.parametrize(
    "line", [b"Label: x\nnocolon\n", b"Label: x\r\r"], ids=["no-colon", "bare-cr-blank"]
)
def test_parse_refuses_a_line_that_hides_the_fields_after_it(line: bytes) -> None:
    """The fields after the line, the digest block among them, were silently missing."""
    blob = b"Origin: x\n" + line + b"SHA256:\n cccc 16 main/binary-amd64/Packages\n"

    with pytest.raises(ReleaseReadException, match="unreadable line"):
        Release(make_storage_mock(), _params()).parse(blob)


def test_parse_nonstandard_continuation_lines() -> None:
    """Bare unindented continuation tokens (e.g. ProxySQL) must be folded correctly."""
    blob = b"Origin: example\nArchitectures: amd64\narm64\nComponents: main\n"
    r = Release(make_storage_mock(), _params())
    r.parse(blob)

    assert "arm64" in r.fields["Architectures"]
    assert "amd64" in r.fields["Architectures"]
    assert r.fields["Components"] == "main"


def test_parse_stray_bare_token_in_hash_block_not_folded() -> None:
    """A stray bare token before a hash entry must not be folded, preventing triple mis-alignment.

    With context-unaware folding the token would be merged into the field-name line
    (e.g. ``SHA256: stray``), shifting the ``(digest, size, filename)`` triples so
    that ``stray`` becomes the recorded digest value — silently wrong, no exception.
    """
    blob = (
        b"Origin: example\n"
        b"Components: main\n"
        b"SHA256:\n"
        b"stray\n"  # bare token inside hash block — must NOT be folded onto SHA256:
        b" aaaa             8 main/binary-amd64/Packages\n"
    )
    r = Release(make_storage_mock(), _params())
    r.parse(blob)

    assert "main/binary-amd64/Packages" in r.digests
    pkg_digests = r.digests["main/binary-amd64/Packages"]
    assert pkg_digests.get("SHA256") == "aaaa"
    assert pkg_digests.get("SHA256") != "stray"


def test_listed_indices_prefixes_componented_paths() -> None:
    """Each digest key becomes a full `dists/<dist>/` storage path, sorted by key."""
    r = Release(make_storage_mock(), _params())
    r.digests = {
        "main/i18n/Translation-en.bz2": {"SHA256": "bbbb", "Size": "2"},
        "main/dep11/Components-amd64.yml.gz": {"SHA256": "aaaa", "Size": "1"},
    }
    assert r.listed_indices() == [
        IndexEntry(
            "main/dep11/Components-amd64.yml.gz",
            "dists/bookworm/main/dep11/Components-amd64.yml.gz",
            {"SHA256": "aaaa", "Size": "1"},
        ),
        IndexEntry(
            "main/i18n/Translation-en.bz2",
            "dists/bookworm/main/i18n/Translation-en.bz2",
            {"SHA256": "bbbb", "Size": "2"},
        ),
    ]


def test_listed_indices_flat_real_dist_prefixes_dist() -> None:
    p = RepoParams(dist="stable", verify_gpg=False, verify_digests=False)
    p.is_flat = True
    r = Release(make_storage_mock(), p)
    r.digests = {"Packages.xz": {"SHA256": "aaaa"}}
    assert r.listed_indices() == [
        IndexEntry("Packages.xz", "stable/Packages.xz", {"SHA256": "aaaa"})
    ]


def test_listed_indices_rootless_flat_returns_key() -> None:
    p = RepoParams(dist="/", verify_gpg=False, verify_digests=False)
    p.is_flat = True
    r = Release(make_storage_mock(), p)
    r.digests = {"Packages.xz": {"SHA256": "aaaa"}}
    assert r.listed_indices() == [IndexEntry("Packages.xz", "Packages.xz", {"SHA256": "aaaa"})]


def test_listed_indices_leaves_out_the_root_release_files() -> None:
    """A Release can list itself or its signatures; a per-arch `Release` is an index like any."""
    r = Release(make_storage_mock(), _params())
    per_arch = "main/binary-amd64/Release"
    r.digests = {key: {} for key in ("InRelease", "Release", "Release.gpg", per_arch)}
    assert [entry.key for entry in r.listed_indices()] == [per_arch]


def test_listed_indices_leaves_out_a_listed_package() -> None:
    """A Release can list a package too, which `listed_files` returns."""
    r = Release(make_storage_mock(), _params())
    index, package = "main/binary-amd64/Packages.gz", "main/pool/f/foo/foo_1_amd64.deb"
    r.digests = {package: {}, index: {}}
    assert [entry.key for entry in r.listed_files()] == [index, package]
    assert [entry.key for entry in r.listed_indices()] == [index]


def test_listed_indices_empty_release_returns_empty() -> None:
    """A Release with no digest block lists nothing."""
    assert Release(make_storage_mock(), _params()).listed_indices() == []


# --- layout paths come from RepoParams.indices_path -----------------------------------------


def _flat_params(dist: str = "bookworm") -> RepoParams:
    """Params for a flat repo, as a two-field deb source produces."""
    p = RepoParams(dist=dist, verify_gpg=False, verify_digests=False)
    p.is_flat = True
    return p


def test_setup_flat_real_dist_writes_the_root_release_under_the_dist() -> None:
    """A flat repo publishes its manifest under `<dist>/`, where its loader looks."""
    r = RootRelease(make_storage_mock(), _flat_params())
    r.setup(fields={"Origin": "test"})

    assert r.filename == "bookworm/Release"
    assert r.found_indices_files == ["bookworm/Release"]


def test_setup_rootless_flat_writes_the_bare_root_release() -> None:
    """A rootless flat repo has no prefix to add."""
    r = RootRelease(make_storage_mock(), _flat_params(dist="/"))
    r.setup(fields={"Origin": "test"})

    assert r.filename == "Release"


def test_find_file_flat_real_dist_reads_the_root_release_setup_wrote() -> None:
    """The write and read paths agree, so a written Release is found again."""
    storage = MagicMock()
    storage.exists.side_effect = lambda path: path in {"bookworm/Release", "bookworm/Release.gpg"}
    storage.get.side_effect = capped_get(lambda path: b"Origin: x\n")

    r = RootRelease(storage, _flat_params())
    r.load()
    assert r.filename == "bookworm/Release"


def _listing(key: str) -> HexDigests:
    """A root digest table listing `key`, so `load_component` reads the per-arch Release there.

    It records no digests, so it serves only tests with digest verification off.
    """
    root = HexDigests()
    root.digests[key] = {}
    return root


def test_find_file_source_arch_reads_the_source_release() -> None:
    """A source component Release lives under `source/`, like its `Sources` index."""
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: b"Origin: x\n")

    r = Release(storage, _params())
    r.load_component("main", "source", _listing("main/source/Release"))

    assert r.filename == "dists/bookworm/main/source/Release"


def test_find_file_flat_component_release_path_carries_no_leading_slash() -> None:
    """An empty prefix must not produce an absolute, root-escaping key."""
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: b"Origin: x\n")

    r = Release(storage, _flat_params())
    r.load_component("main", "amd64", _listing("binary-amd64/Release"))

    assert r.filename == "bookworm/binary-amd64/Release"
    assert not r.filename.startswith("/")


@pytest.mark.parametrize("arch", ["amd64", "source"])
@pytest.mark.parametrize("params_fn", [_params, _flat_params, lambda: _flat_params("/")])
def test_find_file_reads_the_component_release_setup_wrote(
    params_fn: Callable[[], RepoParams], arch: str
) -> None:
    """One composition for both sides, so a written component Release is found again."""
    storage = MagicMock()
    storage.get.side_effect = capped_get(lambda path: b"Origin: x\n")

    writer = Release(storage, params_fn())
    writer.setup_component("main", arch)

    storage.exists.side_effect = lambda path: path == writer.filename
    reader = Release(storage, params_fn())
    assert writer.filename is not None
    root = _listing(reader.params.release_key(writer.filename))
    reader.load_component("main", arch, root)

    assert reader.filename == writer.filename


@pytest.mark.parametrize(("comp", "arch"), [("main", ""), ("", "amd64")])
def test_component_entry_points_refuse_an_empty_coordinate(comp: str, arch: str) -> None:
    """An empty arch composed `binary-/Release`, an empty component the root Release path."""
    storage = MagicMock()
    r = Release(storage, _params())

    with pytest.raises(ValueError, match="needs a component and an arch"):
        r.load_component(comp, arch, RootRelease(r.storage, r.params))
    with pytest.raises(ValueError, match="needs a component and an arch"):
        r.setup_component(comp, arch)

    storage.exists.assert_not_called()
    storage.get.assert_not_called()
    assert r.filename is None


def test_setup_copies_the_fields_it_is_given() -> None:
    """The caller's mapping, e.g. a module-level default, must not gain generated fields."""
    fields = {"Components": "main"}
    RootRelease(make_storage_mock(), _params()).setup(fields=fields)
    assert fields == {"Components": "main"}


def test_load_component_release_verifies_against_its_flat_release_key() -> None:
    """The verify key matches the key `Component.save` writes for a flat repo.

    The root's digest table is all `load_component` reads, so a bare `HexDigests` stands in.
    """
    data = b"Origin: x\n"
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: data)

    params = _flat_params()
    params.verify_digests = True
    root_digests = HexDigests()
    root_digests.digests["binary-amd64/Release"] = calc_digests(data)

    sub = Release(storage, params)
    assert sub.load_component("main", "amd64", root_release=root_digests) is True


@pytest.mark.parametrize("verify_digests", [True, False])
def test_load_component_skips_a_release_the_root_release_does_not_list(
    verify_digests: bool,
) -> None:
    """An unlisted per-arch Release is absent, as apt reads it, so a soft 404 is never read."""
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: b"<html>Not found</html>\n")
    params = _params(verify_digests=verify_digests)
    root_release = RootRelease(storage, params)
    root_release.digests["main/binary-amd64/Packages.gz"] = {"SHA256": "ffffff", "Size": "1"}

    sub = Release(storage, params)

    assert sub.load_component("main", "amd64", root_release=root_release) is False
    assert sub.filename is None
    storage.exists.assert_not_called()
    storage.get.assert_not_called()


@pytest.mark.parametrize("listed", [False, True], ids=["unlisted", "listed-but-missing"])
def test_load_component_absent_drops_the_previous_load(listed: bool) -> None:
    """An absent per-arch Release leaves nothing of an earlier load on a reused object."""
    data = b"Component: main\nArchitecture: amd64\n"
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: data)
    r = Release(storage, _params())
    assert r.load_component("main", "amd64", _listing("main/binary-amd64/Release")) is True

    storage.exists.return_value = False
    root = _listing("main/binary-amd64/Release") if listed else HexDigests()

    assert r.load_component("main", "amd64", root) is False
    assert r.filename is None
    assert not r.is_loaded
    assert r.is_empty()
    assert r.get_indices_paths() == []


@pytest.mark.parametrize("status", [403, 410])
def test_load_component_reads_a_refused_release_as_missing(status: int) -> None:
    storage = MagicMock()
    storage.exists.side_effect = http_error(status)
    r = Release(storage, _params())

    assert r.load_component("main", "amd64", _listing("main/binary-amd64/Release")) is False
    assert not r.is_loaded
    storage.get.assert_not_called()


def test_load_component_raises_any_other_probe_failure() -> None:
    storage = MagicMock()
    storage.exists.side_effect = http_error(503)

    with pytest.raises(StorageException, match="status 503"):
        Release(storage, _params()).load_component(
            "main", "amd64", _listing("main/binary-amd64/Release")
        )


# ---------- Root Release files

_RELEASE_BODY = b"Origin: detached\nDate: Sat, 07 Sep 2024 10:00:00 UTC\n"


_ROOT_FILES = {
    "dists/bookworm/Release": _RELEASE_BODY,
    "dists/bookworm/Release.gpg": b"detached signature",
    "dists/bookworm/InRelease": make_clearsigned(_RELEASE_BODY),
}


def _root_storage(files: dict[str, bytes]) -> MagicMock:
    storage = MagicMock()
    storage.exists.side_effect = lambda path: path in files
    storage.get.side_effect = capped_get(lambda path: files[path])
    return storage


@pytest.mark.parametrize("verify_gpg", [True, False])
def test_load_root_records_the_bytes_and_digests_of_every_root_file(verify_gpg: bool) -> None:
    """Sync writes each root file from these bytes -> CRYPTO.md#verification-order."""
    r = RootRelease(
        _root_storage(_ROOT_FILES), _params(verify_gpg=verify_gpg), gpg=_accepting_gpg()
    )
    r.load()

    assert r.root_files == _ROOT_FILES
    assert set(r.root_digests) <= ROOT_RELEASE_KEYS
    assert r.root_digests == {
        "Release": calc_digests(_ROOT_FILES["dists/bookworm/Release"]),
        "Release.gpg": calc_digests(_ROOT_FILES["dists/bookworm/Release.gpg"]),
        "InRelease": calc_digests(_ROOT_FILES["dists/bookworm/InRelease"]),
    }


def test_load_root_refuses_a_root_file_past_the_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A root Release file is read before its signature is checked, so its size is capped."""
    monkeypatch.setattr(release_module, "MAX_RELEASE_BYTES", len(_RELEASE_BODY))
    storage = _root_storage(_ROOT_FILES)

    with pytest.raises(ReleaseReadException, match="InRelease' is larger than"):
        RootRelease(storage, _params()).load()


def test_load_component_refuses_a_release_larger_than_the_root_release_records() -> None:
    """The root Release records the per-arch Release size, so a longer body is refused."""
    data = b"Origin: x\n"
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: data + b"padding")
    params = _flat_params()
    params.verify_digests = True
    root_release = RootRelease(storage, _flat_params())
    root_release.digests["binary-amd64/Release"] = calc_digests(data)

    with pytest.raises(ChecksumException, match="larger than the root Release records"):
        Release(storage, params).load_component("main", "amd64", root_release=root_release)


def _accepting_gpg() -> MagicMock:
    """A GnuPG double accepting every signature and returning what `verify` returns."""
    gpg = MagicMock()
    gpg.verify.side_effect = lambda data, detach_sign=None: (
        data if detach_sign else cleartext_body(data)
    )
    return gpg


def test_load_root_skips_a_detached_signature_without_its_release(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing verifies an unpaired `Release.gpg`, so a sync must not mirror it."""
    junk = b"JUNK not a signature"
    files = {
        "dists/bookworm/Release.gpg": junk,
        "dists/bookworm/InRelease": make_clearsigned(_RELEASE_BODY),
    }
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=_accepting_gpg())

    with caplog.at_level(logging.WARNING):
        r.load()

    assert r.get_indices_paths() == ["dists/bookworm/InRelease"]
    assert "Release.gpg" not in r.root_digests
    assert "signs no dists/bookworm/Release" in caplog.text


def test_load_root_checks_every_signed_form_it_mirrors() -> None:
    """An `InRelease` next to a detached `Release` is copied too, so it is checked too."""
    gpg = _accepting_gpg()
    r = RootRelease(_root_storage(_ROOT_FILES), _params(verify_gpg=True), gpg=gpg)
    r.load()

    assert r.filename == "dists/bookworm/Release"
    assert r.fields["Origin"] == "detached"
    gpg.verify.assert_any_call(_ROOT_FILES["dists/bookworm/InRelease"])
    gpg.verify.assert_any_call(
        _ROOT_FILES["dists/bookworm/Release"], detach_sign=_ROOT_FILES["dists/bookworm/Release.gpg"]
    )


@pytest.mark.parametrize(
    "files",
    [
        {
            **_ROOT_FILES,
            "dists/bookworm/InRelease": make_clearsigned(
                _RELEASE_BODY.replace(b"07 Sep", b"10 Jun")
            ),
        },
        {
            "dists/bookworm/Release": _RELEASE_BODY.replace(b"07 Sep", b"10 Jun"),
            "dists/bookworm/InRelease": make_clearsigned(_RELEASE_BODY),
        },
    ],
    ids=["stale-inrelease-beside-detached", "unsigned-release-beside-inrelease"],
)
def test_load_root_refuses_signed_forms_that_differ(files: dict[str, bytes]) -> None:
    """Freshness reads one form while sync mirrors both, and apt prefers `InRelease`."""
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=_accepting_gpg())

    with pytest.raises(ChecksumException, match="different content"):
        r.load()


@pytest.mark.parametrize(
    "release",
    [
        _RELEASE_BODY.replace(b"\n", b"\r\n"),
        _RELEASE_BODY.replace(b"detached\n", b"detached \t\n"),
        _RELEASE_BODY.rstrip(b"\n"),
        _RELEASE_BODY + b"\n",
    ],
    ids=["crlf", "trailing-whitespace", "no-final-newline", "trailing-blank-line"],
)
def test_load_root_accepts_signed_forms_that_canonicalize_alike(
    release: bytes,
) -> None:
    files = {**_ROOT_FILES, "dists/bookworm/Release": release}
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=_accepting_gpg())

    r.load()


def test_load_root_accepts_an_inrelease_with_a_blank_line_before_the_signature() -> None:
    """Regression #17: the signed text ends in one more empty line than the `Release`, which
    carries nothing in deb822, yet the load refused the pair as carrying different content."""
    files = {**_ROOT_FILES, "dists/bookworm/InRelease": make_clearsigned(_RELEASE_BODY + b"\n")}
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=_accepting_gpg())

    r.load()

    assert r.fields["Origin"] == "detached"


def test_load_root_without_a_keyring_does_not_compare_the_signed_forms() -> None:
    """The sync target is not verified; refusing it would drop the Date it floors on."""
    files = {**_ROOT_FILES, "dists/bookworm/InRelease": make_clearsigned(b"Origin: other\n")}
    r = RootRelease(_root_storage(files), _params(verify_gpg=True))

    r.load()
    assert r.fields["Origin"] == "detached"


def _refusing_gpg(*, inline: bool = False, detached: bool = False) -> MagicMock:
    """`_accepting_gpg`, but refusing the signature forms named."""
    gpg = _accepting_gpg()
    accept = gpg.verify.side_effect

    def verify(data: bytes, detach_sign: bytes | None = None) -> bytes:
        if inline if detach_sign is None else detached:
            raise GPGVerifyException("GPG not valid signature!")
        verified: bytes = accept(data, detach_sign)
        return verified

    gpg.verify.side_effect = verify
    return gpg


@pytest.mark.parametrize(
    "absent",
    [set(), {"Release.gpg"}, {"Release.gpg", "Release"}],
    ids=["beside-release-gpg", "beside-unsigned-release", "inrelease-only"],
)
def test_load_root_refuses_a_refused_inrelease(absent: set[str]) -> None:
    """A good `Release.gpg` does not stand in (#57): apt prefers the mirrored `InRelease`, and
    would refuse it."""
    files = {k: v for k, v in _ROOT_FILES.items() if k.rpartition("/")[2] not in absent}
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=_refusing_gpg(inline=True))

    with pytest.raises(GPGVerifyException, match="not valid signature"):
        r.load()


def test_load_root_refuses_a_bad_detached_signature_beside_a_good_inrelease() -> None:
    """Both forms are mirrored, so a good `InRelease` does not stand in for `Release.gpg`."""
    r = RootRelease(
        _root_storage(_ROOT_FILES), _params(verify_gpg=True), gpg=_refusing_gpg(detached=True)
    )

    with pytest.raises(GPGVerifyException, match="not valid signature"):
        r.load()


_INRELEASE_BODY = b"Origin: inline\nDate: Sat, 07 Sep 2024 10:00:00 UTC\n"
_INRELEASE = make_clearsigned(_INRELEASE_BODY)


@pytest.mark.parametrize(
    "files",
    [
        {"dists/bookworm/InRelease": _INRELEASE},
        {"dists/bookworm/Release": b"Origin: unsigned\n", "dists/bookworm/InRelease": _INRELEASE},
    ],
    ids=["inrelease-only", "release-without-gpg"],
)
def test_load_root_without_a_keyring_parses_the_inrelease_body(files: dict[str, bytes]) -> None:
    """A sync target loads without gpg, yet its Date still floors the source."""
    r = RootRelease(_root_storage(files), _params(verify_gpg=True), gpg=None)
    r.load()

    assert r.filename == "dists/bookworm/InRelease"
    assert dict(r.fields) == {"Origin": "inline", "Date": "Sat, 07 Sep 2024 10:00:00 UTC"}
    assert r.root_digests["InRelease"] == calc_digests(_INRELEASE)
    assert r.root_files == files  # as fetched, the signature included

    older = _dated({"Date": OLD_DATE})
    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        older.check_fresh_against(r.fields["Date"], NOW)


def test_load_root_without_a_keyring_hashes_the_body_the_source_hashes() -> None:
    """Both sides hash the signed body, so an unchanged source does not force indices."""
    import hashlib

    r = RootRelease(
        _root_storage({"dists/bookworm/InRelease": _INRELEASE}), _params(verify_gpg=True)
    )
    r.load()

    assert r.content_sha256 == hashlib.sha256(_INRELEASE_BODY).hexdigest()


def test_load_root_without_a_keyring_refuses_a_malformed_inrelease() -> None:
    storage = _root_storage({"dists/bookworm/InRelease": _INRELEASE + b"unsigned tail\n"})
    with pytest.raises(GPGVerifyException, match="after the signature"):
        RootRelease(storage, _params(verify_gpg=True)).load()


def test_load_root_refuses_an_unsigned_release_when_signatures_are_checked() -> None:
    """The repository exists, so the failure must not read as not-found."""
    storage = _root_storage({"dists/bookworm/Release": _RELEASE_BODY})
    r = RootRelease(storage, _params(verify_gpg=True), gpg=_accepting_gpg())

    with pytest.raises(ReleaseReadException, match="signature file missing") as excinfo:
        r.load()
    assert not isinstance(excinfo.value, ReleaseNotFoundException)


@pytest.mark.parametrize(
    ("verify_gpg", "gpg"),
    [(False, MagicMock()), (False, None), (True, None)],
    ids=["skip-verify-gpg", "skip-verify", "sync-target"],
)
def test_load_root_reads_an_unsigned_release_when_signatures_are_not_checked(
    verify_gpg: bool, gpg: MagicMock | None
) -> None:
    storage = _root_storage({"dists/bookworm/Release": _RELEASE_BODY})
    r = RootRelease(storage, _params(verify_gpg=verify_gpg), gpg=gpg)

    r.load()
    assert r.fields["Origin"] == "detached"
    if gpg is not None:
        gpg.verify.assert_not_called()


def _refusing_storage(held: set[str], status: int = 403) -> MagicMock:
    """A storage serving the `held` root files and refusing every other one."""
    files = {path: data for path, data in _ROOT_FILES.items() if path.rpartition("/")[2] in held}
    storage = _root_storage(files)

    def exists(path: str) -> bool:
        if path not in files:
            raise http_error(status)
        return True

    storage.exists.side_effect = exists
    return storage


@pytest.mark.parametrize("status", [403, 410])
@pytest.mark.parametrize(
    ("held", "verify_gpg"),
    [
        ({"Release", "Release.gpg"}, True),
        ({"Release", "InRelease"}, True),
        ({"InRelease"}, True),
        ({"Release", "Release.gpg"}, False),
        ({"InRelease"}, False),
        ({"Release"}, False),
    ],
)
def test_load_root_reads_a_refused_root_file_as_missing(
    held: set[str], verify_gpg: bool, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression (#103): Amazon S3 can answer 403 for a file that does not exist."""
    gpg = _accepting_gpg()
    r = RootRelease(_refusing_storage(held, status), _params(verify_gpg=verify_gpg), gpg=gpg)

    with caplog.at_level(logging.WARNING):
        r.load()

    assert r.fields["Origin"] == "detached"
    assert set(r.root_digests) == held
    # every signature found is still checked
    assert gpg.verify.call_count == (len(held - {"Release"}) if verify_gpg else 0)
    refused = [key for key in ("Release", "Release.gpg", "InRelease") if key not in held]
    assert [line.partition(":")[0] for line in caplog.messages] == [
        f"dists/bookworm/{key} refused, read as missing" for key in refused
    ]


@pytest.mark.parametrize(
    ("held", "verify_gpg"),
    [(set(), True), (set(), False), ({"Release.gpg"}, True), ({"Release"}, True)],
    ids=["none", "none-skip-verify-gpg", "signature-alone", "no-signature"],
)
def test_load_root_raises_a_refusal_it_cannot_go_on_without(
    held: set[str], verify_gpg: bool
) -> None:
    """A refused Release must not read as an empty repository, nor a refused signature as an
    unsigned one while signatures are checked."""
    r = RootRelease(_refusing_storage(held), _params(verify_gpg=verify_gpg), gpg=_accepting_gpg())

    with pytest.raises(StorageHTTPStatusException, match="status 403"):
        r.load()


def test_load_root_still_refuses_a_bad_signature_beside_a_refused_one() -> None:
    r = RootRelease(
        _refusing_storage({"Release", "Release.gpg"}),
        _params(verify_gpg=True),
        gpg=_refusing_gpg(detached=True),
    )

    with pytest.raises(GPGVerifyException, match="not valid signature"):
        r.load()


def test_load_root_raises_any_other_probe_failure() -> None:
    """A 503 beside a good signature may pass, so it does not read as missing."""
    with pytest.raises(StorageHTTPStatusException, match="status 503"):
        RootRelease(_refusing_storage({"Release", "Release.gpg"}, 503), _params()).load()


def test_load_root_reads_an_inrelease_body_unverified_with_verification_disabled() -> None:
    """`--skip-verify-gpg` reads an `InRelease`-only repository as apt's `trusted=yes` does."""
    gpg = MagicMock()
    r = RootRelease(_root_storage({"dists/bookworm/InRelease": _INRELEASE}), _params(), gpg=gpg)

    r.load()
    assert r.filename == "dists/bookworm/InRelease"
    assert r.fields["Origin"] == "inline"
    gpg.verify.assert_not_called()


def test_load_root_falls_back_to_latin_1_for_an_inrelease_body() -> None:
    """The signed body is decoded as a detached `Release` is, latin-1 fallback included."""
    inrelease = _INRELEASE.replace(b"Origin: inline", b"Origin: Caf\xe9")
    r = RootRelease(_root_storage({"dists/bookworm/InRelease": inrelease}), _params())

    r.load()
    assert r.fields["Origin"] == "Café"


def test_reset_drops_the_root_files_and_digests() -> None:

    r = RootRelease(_root_storage(_ROOT_FILES), _params())
    r.load()

    assert r.root_digests
    assert r.root_files
    r.reset()
    assert r.root_digests == {}
    assert r.root_files == {}


# ---------- Release dates


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Sat, 10 Jun 2023 08:47:46 UTC", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        ("Sat, 10 Jun 2023 08:47:46 GMT", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        ("Sat, 10 Jun 2023 08:47:46 -0000", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        (
            "Sat, 10 Jun 2023 10:47:46 +0200",
            datetime(2023, 6, 10, 10, 47, 46, tzinfo=timezone(timedelta(hours=2))),
        ),
    ],
)
def test_parse_release_date_returns_an_aware_date(value: str, expected: datetime) -> None:
    parsed = parse_release_date(value)
    assert parsed == expected
    assert parsed.tzinfo is not None


@pytest.mark.parametrize(
    ("value", "year"),
    [
        ("Sat, 10 Jun 0049 08:47:46 UTC", 2049),
        ("Sat, 10 Jun 0099 08:47:46 UTC", 1999),
        ("Sat, 10 Jun 23 08:47:46 UTC", 2023),
        ("Wed Dec  9 00:36:17 0049", 2049),
        ("Wed Dec  9 00:36:17 0099", 1999),
    ],
    ids=["rfc-0049", "rfc-0099", "rfc-two-digit", "asctime-0049", "asctime-0099"],
)
def test_parse_release_date_reads_a_year_below_100_as_email_utils_does(
    value: str, year: int
) -> None:
    assert parse_release_date(value).year == year


@pytest.mark.parametrize(
    "value",
    [
        "Sat, 10 Jun 2023 08:47:46 CEST",
        "Sat, 10 Jun 2023 08:47:46",
        "Sat, 10 Jun 2023 08:47:46 UTC garbage",
        "yesterday",
        "",
    ],
    ids=["named-zone", "no-zone", "trailing-text", "not-a-date", "empty"],
)
def test_parse_release_date_rejects_a_value_without_an_accepted_zone(value: str) -> None:
    """An unrecognised zone name would otherwise read silently as UTC."""
    with pytest.raises(ValueError, match="with a UTC or numeric zone"):
        parse_release_date(value)


@pytest.mark.parametrize(
    "value",
    [
        "Sat, 10 Jun 2023 08:47:46 CEST UTC",
        "Sat, 10 Jun 2023 08:47:46 +0200 junk UTC",
        "Mon, 01 Jan 2024 00:00:00 +0000 " + "x" * 200 + " +0000",
        "Sat, Sat, 10 Jun 2023 08:47:46 UTC",
    ],
    ids=["named-zone-then-utc", "junk-then-utc", "long-text-between-zones", "two-weekdays"],
)
def test_parse_release_date_refuses_tokens_past_the_zone_it_reads(value: str) -> None:
    """Regression: the zone rule checked the last token, but the parser reads the fifth, so
    `CEST UTC` read as UTC, two hours off, and any text between them was accepted."""
    with pytest.raises(ValueError, match=r"^not an RFC 2822 date: "):
        parse_release_date(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("10 Jun 2023 08:47:46 UTC", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        ("Sat 10 Jun 2023 08:47:46 UTC", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        ("sat, 10 Jun 2023 08:47:46 UTC", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        # email.utils drops any first token ending in a comma, weekday or not
        ("Foo, 10 Jun 2023 08:47:46 UTC", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        ("Sat,  10 Jun 2023 08:47:46 Z", datetime(2023, 6, 10, 8, 47, 46, tzinfo=UTC)),
        # five tokens with a zone last; email.utils reads their order, so asctime with a zone passes
        ("Wed Dec 9 00:36:17 2026 UTC", datetime(2026, 12, 9, 0, 36, 17, tzinfo=UTC)),
    ],
    ids=[
        "no-weekday",
        "weekday-without-comma",
        "lowercase-weekday",
        "comma-token",
        "extra-space",
        "asctime-order-with-zone",
    ],
)
def test_parse_release_date_accepts_the_leading_token_and_spacing_email_utils_drops(
    value: str, expected: datetime
) -> None:
    assert parse_release_date(value) == expected


@pytest.mark.parametrize("value", ["garbage UTC", "Sat, 99 Foo 2023 08:47:46 UTC"])
def test_parse_release_date_rejects_an_unparsable_date_in_an_accepted_zone(value: str) -> None:
    """The zone check passes, so the date body itself is what is refused."""
    with pytest.raises(ValueError, match=r"^not an RFC 2822 date: "):
        parse_release_date(value)


@pytest.mark.parametrize("value", ["x" * 100_000, "x" * 100_000 + " UTC"], ids=["zone", "body"])
def test_parse_release_date_shortens_the_value_it_refuses(value: str) -> None:
    """Regression: the refused value was quoted whole, so a megabyte `Date` became a megabyte
    message -> [STYLE.md](../STYLE.md#logging)."""
    with pytest.raises(ValueError, match=r"\.\.\.\(\+\d+ chars\)$") as raised:
        parse_release_date(value)

    assert len(str(raised.value)) < 200


@pytest.mark.parametrize(
    "value",
    [
        "Wed Dec  9 00:36:17 2026",
        "Wed Dec 9 00:36:17 2026",
        "wed dec 9 00:36:17 2026",
        "Wed Dec 9 00:36:17 2026 \t",
        "Wed\tDec 9\t00:36:17 2026",
        " Wed Dec 9 00:36:17 2026",
    ],
    ids=["obs-padding", "single-space", "lowercase", "trailing-blank", "tab", "leading-blank"],
)
def test_parse_release_date_reads_an_asctime_date_as_utc(value: str) -> None:
    """Regression (#29): OBS, as on pkgs.k8s.io, writes asctime with no zone, which apt reads as
    UTC; the zone rule read the year as the zone and refused every such Release."""
    assert parse_release_date(value) == datetime(2026, 12, 9, 0, 36, 17, tzinfo=UTC)


@pytest.mark.parametrize(
    "value",
    [
        "Wed Dec 9 00:36:17 2026 PST",
        "Wed Dec 9 00:36:17 2026 junk",
        "Dec 9 00:36:17 2026",
        "Wed, Dec 9 00:36:17 2026",
        "Wednesday Dec 9 00:36:17 2026",
        "Wed December 9 00:36:17 2026",
        "Wed Dec 9 00:36:17 26",
        "Wed Dec 9 00:36 2026",
        "Wed Dec 9 00:36:17 \u0662\u0660\u0662\u0666",
        "\xa0Wed Dec 9 00:36:17 2026",
        "\u017fat Dec 9 00:36:17 2026",
    ],
    ids=[
        "named-zone",
        "trailing-text",
        "no-weekday",
        "comma-weekday",
        "full-weekday",
        "full-month",
        "short-year",
        "no-seconds",
        "non-ascii-digits",
        "non-ascii-blank",
        "non-ascii-letter",
    ],
)
def test_parse_release_date_refuses_asctime_beyond_the_form_apt_reads(value: str) -> None:
    """`email.utils` would read each of these, `PST` as -0800; apt refuses them."""
    with pytest.raises(ValueError, match="with a UTC or numeric zone"):
        parse_release_date(value)


@pytest.mark.parametrize("value", ["Wed Feb 30 00:00:00 2026", "Wed Dec 9 25:00:00 2026"])
def test_parse_release_date_rejects_an_impossible_asctime_date(value: str) -> None:
    with pytest.raises(ValueError, match=r"^not an RFC 2822 date: "):
        parse_release_date(value)


# ---------- Release freshness

OLD_DATE = "Sat, 10 Jun 2023 08:47:46 UTC"
NEW_DATE = "Sat, 07 Sep 2024 10:00:00 UTC"
LATER_DATE = "Wed, 01 Jan 2031 00:00:00 UTC"
NOW = datetime(2025, 1, 1, tzinfo=UTC)


def _dated(fields: dict[str, str]) -> RootRelease:
    """A real root Release with only header fields, as a loaded or unloaded repo holds them."""
    release = RootRelease(make_storage_mock(), _params())
    release.fields = dict(fields)
    return release


@pytest.mark.parametrize(
    "src_date",
    [NEW_DATE, OLD_DATE, "Sat Jun 10 08:47:46 2023"],
    ids=["newer", "equal", "equal-asctime"],
)
def test_fresh_accepts_a_source_not_older_than_the_target(src_date: str) -> None:
    _dated({"Date": src_date}).check_fresh_against(OLD_DATE, NOW)


def test_fresh_refuses_a_source_older_than_the_target() -> None:
    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        _dated({"Date": OLD_DATE}).check_fresh_against(NEW_DATE, NOW)


def test_fresh_refuses_an_asctime_source_older_than_an_rfc_2822_target() -> None:
    """An OBS source (#29) is compared in UTC with a target dated in RFC 2822 form."""
    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        _dated({"Date": "Sat Jun 10 08:47:45 2023"}).check_fresh_against(OLD_DATE, NOW)


def test_fresh_refuses_a_source_older_than_an_asctime_target() -> None:
    """A target stored from an OBS source (#29) still floors the next sync, in UTC."""
    with pytest.raises(ReleaseFreshnessException, match="older than the target"):
        _dated({"Date": "Sat, 10 Jun 2023 08:47:45 UTC"}).check_fresh_against(
            "Sat Jun 10 08:47:46 2023", NOW
        )


def test_fresh_refuses_an_expired_source() -> None:
    source = _dated({"Date": NEW_DATE, "Valid-Until": NEW_DATE})
    with pytest.raises(ReleaseFreshnessException, match="expired"):
        source.check_fresh_against(OLD_DATE, NOW)


def test_fresh_refuses_a_source_expired_under_a_lowercase_name() -> None:
    """A `valid-until:` read as missing, so an expired Release synced."""
    source = _dated({"Date": NEW_DATE, "valid-until": NEW_DATE})
    with pytest.raises(ReleaseFreshnessException, match="expired"):
        source.check_fresh_against(OLD_DATE, NOW)


def test_fresh_compares_a_source_date_under_a_lowercase_name() -> None:
    """A `date:` read as missing, so the source was refused for having no `Date`."""
    with pytest.raises(ReleaseFreshnessException, match="older"):
        _dated({"date": OLD_DATE}).check_fresh_against(NEW_DATE, NOW)


def test_fresh_refuses_a_source_expired_in_asctime_form() -> None:
    source = _dated({"Date": NEW_DATE, "Valid-Until": "Sat Sep 07 10:00:00 2024"})
    with pytest.raises(ReleaseFreshnessException, match="expired"):
        source.check_fresh_against(OLD_DATE, NOW)


def test_fresh_accepts_a_source_valid_until_later() -> None:
    _dated({"Date": NEW_DATE, "Valid-Until": LATER_DATE}).check_fresh_against(OLD_DATE, NOW)


@pytest.mark.parametrize("field", ["Date", "Valid-Until"])
def test_fresh_refuses_a_malformed_source_date(field: str) -> None:
    source = _dated({"Date": NEW_DATE, field: "yesterday"})
    with pytest.raises(ReleaseFreshnessException, match=f"source {field} is"):
        source.check_fresh_against(OLD_DATE, NOW)


def test_fresh_refuses_a_source_without_date_against_a_dated_target() -> None:
    with pytest.raises(ReleaseFreshnessException, match="has no Date") as excinfo:
        _dated({}).check_fresh_against(OLD_DATE, NOW)
    assert quote_brief(OLD_DATE) in str(excinfo.value)


def test_fresh_does_not_compare_with_an_unloaded_target() -> None:
    _dated({"Date": OLD_DATE}).check_fresh_against(None, NOW)


def test_fresh_logs_and_skips_a_malformed_target_date(caplog: pytest.LogCaptureFixture) -> None:
    """The source is older than any date the target could mean, so a comparison would raise."""
    with caplog.at_level(logging.WARNING):
        _dated({"Date": "Thu, 01 Jan 1970 00:00:00 UTC"}).check_fresh_against("yesterday", NOW)
    assert "not compared with the source" in caplog.text


def test_load_component_refuses_a_file_past_the_cap_no_root_release_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a size the checked root Release records, `MAX_RELEASE_BYTES` caps the read."""
    monkeypatch.setattr(release_module, "MAX_RELEASE_BYTES", 4)
    storage = MagicMock()
    storage.get.side_effect = capped_get(lambda path: b"Origin: x\n")
    r = Release(storage, _params())
    root = _listing("main/binary-amd64/Release")

    with pytest.raises(ReleaseReadException, match="larger than"):
        r.load_component("main", "amd64", root_release=root)


def test_load_component_caps_a_release_whose_recorded_size_is_past_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded `Size` tightens `MAX_RELEASE_BYTES`, never lifts it."""
    monkeypatch.setattr(release_module, "MAX_RELEASE_BYTES", 4)
    data = b"Origin: x\n"
    storage = MagicMock()
    storage.exists.return_value = True
    storage.get.side_effect = capped_get(lambda path: data)
    params = _flat_params()
    params.verify_digests = True
    root_release = RootRelease(storage, _flat_params())
    root_release.digests["binary-amd64/Release"] = {**calc_digests(data), "Size": str(10**12)}

    with pytest.raises(ReleaseReadException, match="larger than"):
        Release(storage, params).load_component("main", "amd64", root_release=root_release)


def test_release_reload_of_an_empty_file_drops_the_previous_parse() -> None:
    """Regression: an empty reload kept the old hash, so a sync read it as unchanged."""
    r = Release(make_storage_mock(), _params())
    r._parse_loaded(b"Origin: x\nSHA256:\n cccc 16 main/binary-amd64/Packages\n")
    assert r.content_sha256

    r.filename = "dists/bookworm/main/binary-amd64/Release"
    r._parse_loaded(b"")

    assert not r.is_loaded
    assert dict(r.fields) == {}
    assert r.digests == {}
    assert r.hashfuns == []
    # found before the parse, so it outlives the reload
    assert r.filename == "dists/bookworm/main/binary-amd64/Release"


def test_components_keeps_safe_tokens_and_drops_each_unsafe_one_with_why() -> None:
    """Each token names a storage directory → VALIDATION.md#index-selection."""
    too_deep = "/".join(["a"] * (MAX_COMPONENT_SEGMENTS + 1))
    release = _dated({"Components": f"main ../x main/source {too_deep} main/debug contrib"})

    assert release.component_tokens() == ReleaseTokens(
        "Components",
        ["main", "main/debug", "contrib"],
        [
            DroppedToken("../x", DropReason.UNSAFE_NAME),
            DroppedToken("main/source", DropReason.INDEX_DIR),
            DroppedToken(too_deep, DropReason.TOO_DEEP),
        ],
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, ReleaseTokens(None, [], [])),
        (
            {"Architectures": "amd64 all Bad! arm64", "Architecture": "i386"},
            ReleaseTokens(
                "Architectures",
                ["amd64", "arm64"],
                [DroppedToken("Bad!", DropReason.NOT_ARCH)],
            ),
        ),
        ({"Architecture": "i386"}, ReleaseTokens("Architecture", ["i386"], [])),
        (
            {"Architecture": "Bad!"},
            ReleaseTokens("Architecture", [], [DroppedToken("Bad!", DropReason.NOT_ARCH)]),
        ),
        ({"Architectures": "", "Architecture": "i386"}, ReleaseTokens("Architectures", [], [])),
    ],
    ids=[
        "no-field",
        "plural-wins-all-skipped",
        "singular-fallback",
        "singular-malformed",
        "empty-plural-still-wins",
    ],
)
def test_architectures_reads_the_plural_field_first_and_drops_malformed_tokens(
    fields: dict[str, str], expected: ReleaseTokens
) -> None:
    assert _dated(fields).arch_tokens() == expected


def test_listed_arch_tokens_reads_selected_components_and_drops_bad_dirs() -> None:
    """A listed directory names an arch or nothing → VALIDATION.md#architectures."""
    release = _dated({})
    for key in (
        "main/binary-amd64/Packages",
        "main/binary-all/Packages",
        "main/binary-Bad!/Packages.xz",
        "main/binary-arm64/Packages.gz",
        "contrib/binary-i386/Packages",
        "main/source/Sources",
    ):
        release.update_digests(key, calc_digests(b""))

    assert release.listed_arch_tokens(["main"]) == ReleaseTokens(
        None, ["amd64", "arm64"], [DroppedToken("Bad!", DropReason.NOT_ARCH)]
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"Architectures": "amd64 all"}, True),
        ({"Architectures": "amd64"}, False),
        ({"Architectures": ""}, True),
        ({"Architecture": "amd64"}, True),
        ({}, True),
        ({"No-Support-for-Architecture-all": "Packages"}, False),
        ({"Architectures": "all amd64", "No-Support-for-Architecture-all": "Packages"}, False),
        ({"Architectures": "all amd64", "no-support-for-architecture-all": "Packages"}, False),
        ({"Architectures": "all", "No-Support-for-Architecture-all": "Contents Packages"}, False),
        ({"Architectures": "all", "No-Support-for-Architecture-all": "Contents"}, True),
    ],
)
def test_reads_arch_all_follows_the_condition_of_apt(
    fields: dict[str, str], expected: bool
) -> None:
    """-> VALIDATION.md#architectures."""
    assert _dated(fields).reads_arch_all() is expected


def test_merge_components_keeps_every_raw_token_and_appends_new_names() -> None:
    """A dropped or unselected token survives the save → VALIDATION.md#repository-index-paths."""
    release = _dated({"Components": "main ../bad contrib"})
    release.merge_components(["contrib", "extra", "main"])
    assert release.fields["Components"] == "main ../bad contrib extra"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"Architectures": "amd64 Bad! all"}, {"Architectures": "amd64 Bad! all riscv64"}),
        ({"Architectures": "all"}, {"Architectures": "all amd64 riscv64"}),
        ({"Architectures": ""}, {"Architectures": ""}),
        ({"Architectures": "Bad!"}, {"Architectures": "Bad! amd64 riscv64"}),
        ({"Architecture": "amd64"}, {"Architecture": "amd64 riscv64"}),
        (
            {"Architectures": "amd64", "Architecture": "arm64"},
            {"Architectures": "amd64 riscv64", "Architecture": "arm64"},
        ),
        ({"Architecture": "Bad!"}, {"Architecture": "Bad!"}),
        ({}, {}),
        ({"Architectures": "amd64\n riscv64"}, {"Architectures": "amd64\n riscv64"}),
    ],
    ids=[
        "appended",
        "all-only",
        "empty",
        "malformed",
        "singular",
        "both",
        "singular-unused",
        "no-field",
        "wrapped-nothing-to-add",
    ],
)
def test_merge_architectures_extends_only_the_field_that_selects(
    fields: dict[str, str], expected: dict[str, str]
) -> None:
    """apt reads every index where none is declared, so a first token would hide the others."""
    release = _dated(fields)
    before = dict(release.fields)
    release.merge_architectures(["amd64", "riscv64"])
    assert dict(release.fields) == before | expected


@pytest.mark.parametrize(
    ("fields", "padded", "target_date"),
    [
        ({"Date": OLD_DATE.replace(" ", " " * 10_000, 1)}, "Date", NEW_DATE),
        (
            {"Date": NEW_DATE, "Valid-Until": NEW_DATE.replace(" ", " " * 10_000, 1)},
            "Valid-Until",
            OLD_DATE,
        ),
    ],
    ids=["older", "expired"],
)
def test_fresh_quotes_a_padded_date_cut_to_the_brief_limit(
    fields: dict[str, str], padded: str, target_date: str
) -> None:
    """A padded date still parses, so the message quotes it cut → STYLE.md#logging."""
    with pytest.raises(ReleaseFreshnessException) as excinfo:
        _dated(fields).check_fresh_against(target_date, NOW)
    assert quote_brief(fields[padded]) in str(excinfo.value)
    assert fields[padded] not in str(excinfo.value)


def test_components_without_the_field_reads_nothing() -> None:
    assert _dated({}).component_tokens() == ReleaseTokens(None, [], [])
