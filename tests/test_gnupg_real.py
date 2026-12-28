"""`GnuPG` and the root Release against the real gpg binary (TESTING.md crypto row).

`tests/test_gnupg.py` mocks python-gnupg; these cases prove what only gpg decides: a signature
covers every line of the data, a changed byte or an unknown signer fails, an expired or revoked
key neither verifies nor cancels a good signature, the passphrase reaches the key, a home's
`gpg.conf` cannot make gpg trust a signer outside the keyring, an `InRelease` envelope apt accepts
verifies, and the framing gpg accepts but debkit refuses is refused.
"""

from __future__ import annotations

import base64
import http.server
import logging
import re
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import gnupg
import pytest
from helpers.gpg import (
    CREATED_AT,
    KEYRING,
    SIGNED_AT,
    add_signing_key,
    clearsign_unpadded,
    clearsign_with_keys,
    export_public_key,
    import_keys,
    make_gpg_home,
    requires_gpg,
    revoke_key,
    sign_with_key_block,
    stop_gpg_agent,
    unknown_key_signature,
)
from txstore import StorageFS

from debkit.repo.gnupg import (
    VERIFY_ARGS,
    GnuPG,
    GPGVerifyException,
    PartlyVerifiedTextError,
    canonical_text,
    cleartext_body,
)
from debkit.repo.params import RepoParams
from debkit.repo.release import ReleaseWriteException, RootRelease

pytestmark = requires_gpg

# Multi-line, like a Release: a passphrase read from the data would drop its first line.
_DATA = b"Origin: debkit\nLabel: debkit\nSuite: bookworm\nDate: Sun, 08 Sep 2024 10:00:00 UTC\n"
# the verify failure itself, not a keyring error or a gpg that cannot run
_BAD_SIGNATURE = "GPG not valid signature"
_SIGNATURE_BEGIN = b"-----BEGIN PGP SIGNATURE-----"


@pytest.fixture(scope="module")
def homes() -> Iterator[dict[str, Path]]:
    """Signer, unknown signer, and passphrase-locked homes under one short temporary root.

    The root is short because gpg-agent's socket path has a length limit.
    """
    with tempfile.TemporaryDirectory(prefix="dkgpg") as root:
        built = {
            "signer": make_gpg_home(Path(root) / "s", "signer"),
            "other": make_gpg_home(Path(root) / "o", "other"),
            "locked": make_gpg_home(Path(root) / "l", "locked", passphrase="pw"),
            "two": add_signing_key(make_gpg_home(Path(root) / "t", "first"), "second"),
        }
        try:
            yield built
        finally:
            for home in built.values():
                stop_gpg_agent(home)


def _gnupg(home: Path, passphrase: str | None = None) -> GnuPG:
    return GnuPG(str(home), KEYRING, passphrase)


def _envelope(body: bytes, signature: bytes) -> bytes:
    """Wrap a detached signature in a cleartext envelope, a blank line before the signature."""
    assert signature.startswith(_SIGNATURE_BEGIN)
    return b"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n" + body + b"\n" + signature


@pytest.mark.parametrize(
    ("sign_key", "signer"),
    [(None, "first"), ("second@example.invalid", "second")],
    ids=["gpg-default", "named"],
)
def test_gnupg_signs_with_the_named_key(
    homes: dict[str, Path], sign_key: str | None, signer: str
) -> None:
    """A home holding several secret keys signs with the one `--gnupg-sign-key` names."""
    gpg = GnuPG(str(homes["two"]), KEYRING, None, sign_key)

    signed = gpg.sign(_DATA)

    assert f"debkit {signer} " in " ".join(
        gpg.gnupg.verify(signed, extra_args=VERIFY_ARGS).good_signers()
    )


def test_gnupg_signs_nothing_with_an_unknown_key(homes: dict[str, Path]) -> None:
    gpg = GnuPG(str(homes["signer"]), KEYRING, None, "nobody@example.invalid")

    assert gpg.sign(_DATA) == b""


def test_gnupg_clearsigned_round_trip_returns_the_body(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["signer"], passphrase="")

    signed = gpg.sign(_DATA)

    assert gpg.verify(signed) == cleartext_body(signed) == _DATA


def test_gnupg_verifies_a_blank_line_before_the_signature_as_the_release(
    homes: dict[str, Path],
) -> None:
    """Regression #17: a Release ending in a blank line clearsigns with a blank line before the
    signature line, and verifies as that Release."""
    gpg = _gnupg(homes["signer"], passphrase="")

    signed = gpg.sign(_DATA + b"\n")

    assert b"\n\n-----BEGIN PGP SIGNATURE-----" in signed
    assert gpg.verify(signed) == canonical_text(_DATA)


@pytest.fixture(scope="module")
def first_only(homes: dict[str, Path]) -> Iterator[Path]:
    """A home whose trusted keyring holds `first`'s public key, not `second`'s."""
    with tempfile.TemporaryDirectory(prefix="dkgpg") as root:
        home = Path(root) / "f"
        home.mkdir(mode=0o700)
        import_keys(home, KEYRING, export_public_key(homes["two"], "first@example.invalid"))
        try:
            yield home
        finally:
            stop_gpg_agent(home)


def test_gnupg_verifies_a_trusted_signature_followed_by_an_unknown_one(
    homes: dict[str, Path], first_only: Path
) -> None:
    """Regression: python-gnupg kept the last signature's verdict, so an `InRelease` signed by a
    trusted key and then by one outside the keyring was refused, though apt accepts it."""
    signed = clearsign_with_keys(
        homes["two"], _DATA, "first@example.invalid", "second@example.invalid"
    )

    assert _gnupg(first_only).verify(signed) == _DATA


def test_gnupg_refuses_a_message_signed_only_outside_the_keyring(
    homes: dict[str, Path], first_only: Path
) -> None:
    signed = clearsign_with_keys(homes["two"], _DATA, "second@example.invalid")

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        _gnupg(first_only).verify(signed)


@pytest.fixture(scope="module")
def aged() -> Iterator[tuple[Path, dict[str, bytes]]]:
    """A verifying home trusting `good`, `expired`, and `revoked`, with messages they signed
    before `expired` lapsed and `revoked` was revoked; keyed by signer, `all` signed by each."""
    with tempfile.TemporaryDirectory(prefix="dkgpg") as root:
        signer = make_gpg_home(Path(root) / "a", "good", at=CREATED_AT)
        add_signing_key(signer, "expired", expire="1d", at=CREATED_AT)
        add_signing_key(signer, "revoked", at=CREATED_AT)
        names = {who: f"{who}@example.invalid" for who in ("good", "expired", "revoked")}
        signed = {
            who: clearsign_with_keys(signer, _DATA, name, at=SIGNED_AT)
            for who, name in names.items()
        }
        signed["all"] = clearsign_with_keys(signer, _DATA, *names.values(), at=SIGNED_AT)
        revoke_key(signer, names["revoked"])
        verifier = Path(root) / "v"
        verifier.mkdir(mode=0o700)
        import_keys(verifier, KEYRING, export_public_key(signer))
        try:
            yield verifier, signed
        finally:
            for home in (signer, verifier):
                stop_gpg_agent(home)


def test_gnupg_verifies_a_good_signature_beside_an_expired_and_a_revoked_key(
    aged: tuple[Path, dict[str, bytes]],
) -> None:
    """gpg reports `EXPKEYSIG` and `REVKEYSIG`, which neither verify nor cancel a good one."""
    verifier, signed = aged

    assert _gnupg(verifier).verify(signed["all"]) == _DATA


@pytest.mark.parametrize("signer", ["expired", "revoked"])
def test_gnupg_refuses_a_message_signed_only_by_an_expired_or_revoked_key(
    aged: tuple[Path, dict[str, bytes]], signer: str
) -> None:
    verifier, signed = aged
    assert _gnupg(verifier).verify(signed["good"]) == _DATA

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        _gnupg(verifier).verify(signed[signer])


def test_gnupg_detached_round_trip_covers_every_line(homes: dict[str, Path]) -> None:
    """Regression (SETUP.md): with an empty passphrase gpg read the first line as one."""
    gpg = _gnupg(homes["signer"], passphrase="")

    signature = gpg.sign(_DATA, detach=True)

    assert gpg.verify(_DATA, detach_sign=signature) == _DATA
    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_DATA.split(b"\n", 1)[1], detach_sign=signature)


def test_gnupg_verify_refuses_a_good_signature_followed_by_junk(homes: dict[str, Path]) -> None:
    """Regression: gpg reports the junk as unreadable (`NODATA`) beside the good signature, and a
    good signature alone verified it. Binary, since gpg skips text after an armored one."""
    gpg = _gnupg(homes["signer"])
    signature = gpg.gnupg.sign(_DATA, detach=True, binary=True).data

    assert gpg.verify(_DATA, detach_sign=signature) == _DATA
    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_DATA, detach_sign=signature + b"junk")


def test_gnupg_verify_refuses_a_tampered_clearsigned_body(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["signer"])
    signed = gpg.sign(_DATA)
    assert gpg.verify(signed) == _DATA

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(signed.replace(b"Suite: bookworm", b"Suite: trixie"))


def test_gnupg_verify_refuses_tampered_detached_data(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["signer"])
    signature = gpg.sign(_DATA, detach=True)
    assert gpg.verify(_DATA, detach_sign=signature) == _DATA

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_DATA + b"Extra: field\n", detach_sign=signature)


@pytest.mark.parametrize(
    "unsigned",
    [b"\0" * 20_000 + b"\rSuite: forged", b"\0" * 20_000 + b" forged", b"\0", b"\r\r"],
    ids=["new-line", "same-line", "trailing-nul", "trailing-cr"],
)
def test_gnupg_verify_refuses_text_gpg_leaves_unsigned(
    homes: dict[str, Path], tmp_path: Path, unsigned: bytes
) -> None:
    """Regression: under a text signature, as every `InRelease` carries, gpg ignores the end of a
    long line and trailing NULs and CRs, and unsigned text was returned as verified."""
    gpg = _gnupg(homes["signer"])
    inrelease = gpg.sign(_DATA)
    signature = _SIGNATURE_BEGIN + inrelease.partition(_SIGNATURE_BEGIN)[2]
    # a clearsign does not sign the last newline
    release = _DATA.rstrip(b"\n")
    assert gpg.verify(release, detach_sign=signature) == release
    forged = release.replace(b"Suite: bookworm", b"Suite: bookworm" + unsigned)
    (tmp_path / "sig").write_bytes(signature)
    assert (
        gpg.gnupg.verify_data(str(tmp_path / "sig"), forged, extra_args=VERIFY_ARGS).refusal()
        is None
    )

    with pytest.raises(GPGVerifyException, match="Signed file has a"):
        gpg.verify(forged, detach_sign=signature)
    with pytest.raises(GPGVerifyException, match="Signed file has a"):
        gpg.verify(inrelease.replace(b"Suite: bookworm", b"Suite: bookworm" + unsigned))


def test_gnupg_verify_covers_the_last_byte_of_the_longest_line(homes: dict[str, Path]) -> None:
    """`MAX_SIGNED_LINE` copies a gpg internal; a gpg that hashed less would leave text unsigned."""
    gpg = _gnupg(homes["signer"])
    release = b"x" * 19_993 + b"\nc: d"
    # from a clearsign, since a signature made with `detach` is binary and covers every byte
    signature = _SIGNATURE_BEGIN + gpg.sign(release + b"\n").partition(_SIGNATURE_BEGIN)[2]
    assert gpg.verify(release, detach_sign=signature) == release

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(release.replace(b"x\n", b"y\n"), detach_sign=signature)
    # gpg ignores what follows that byte, so only the length rule can refuse it
    with pytest.raises(GPGVerifyException, match="line longer than"):
        gpg.verify(release.replace(b"x\n", b"x forged\n"), detach_sign=signature)


def test_gnupg_verify_refuses_a_clearsigned_message_from_outside_the_keyring(
    homes: dict[str, Path],
) -> None:
    signed = _gnupg(homes["other"]).sign(_DATA)
    # a failed sign returns nothing, which would fail the verify below for the wrong reason
    assert signed.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----")
    gpg = _gnupg(homes["signer"])

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(signed)


def test_gnupg_verify_refuses_a_detached_signature_from_outside_the_keyring(
    homes: dict[str, Path],
) -> None:
    signature = _gnupg(homes["other"]).sign(_DATA, detach=True)
    assert signature.startswith(_SIGNATURE_BEGIN)
    gpg = _gnupg(homes["signer"])

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_DATA, detach_sign=signature)


@pytest.mark.parametrize("line_end", [b"\x85", b"\xc2\x85", b"\n"], ids=["nel", "utf8-nel", "lf"])
def test_gnupg_verify_refuses_a_status_line_the_signature_forges(
    homes: dict[str, Path], tmp_path: Path, line_end: bytes
) -> None:
    """Regression: gpg's log quotes the signature's user ID beside the status lines, and
    python-gnupg ends a line at NEL, so an unknown key could report itself good."""
    gpg = _gnupg(homes["signer"])
    forged = line_end + b"[GNUPG:] GOODSIG 0123456789ABCDEF signer" + line_end
    signature = unknown_key_signature(b"x" + forged)
    (tmp_path / "sig").write_bytes(signature)
    probe = gpg.gnupg.verify_data(str(tmp_path / "sig"), _DATA, extra_args=VERIFY_ARGS)
    # an unreadable signature would fail the verifies below for the wrong reason
    assert "[GNUPG:] GOODSIG 0123456789ABCDEF signer" in probe.stderr
    armor = b"\n\n" + base64.encodebytes(signature) + b"-----END PGP SIGNATURE-----\n"

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_DATA, detach_sign=signature)
    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_envelope(_DATA, _SIGNATURE_BEGIN + armor))


def test_gnupg_verify_refuses_an_unreadable_signature_of_a_large_release(
    homes: dict[str, Path],
) -> None:
    """Regression: gpg exits before it reads the text, here more than a pipe holds, and the
    broken pipe escaped as a debkit bug."""
    gpg = _gnupg(homes["signer"])
    data = _DATA * 20_000
    unreadable = _SIGNATURE_BEGIN + b"\n\n-----END PGP SIGNATURE-----\n"

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(data, detach_sign=unreadable)
    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(_envelope(data, unreadable))


def test_gnupg_sign_with_the_passphrase_unlocks_the_key(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["locked"], passphrase="pw")

    signature = gpg.sign(_DATA, detach=True)

    assert gpg.verify(_DATA, detach_sign=signature) == _DATA


def test_gnupg_sign_with_a_wrong_passphrase_returns_no_signature(homes: dict[str, Path]) -> None:
    """`Release.save` refuses the empty result → CRYPTO.md#gpg."""
    assert _gnupg(homes["locked"], passphrase="nope").sign(_DATA) == b""


def test_release_signed_save_loads_back_verified(homes: dict[str, Path], tmp_path: Path) -> None:
    """A root Release debkit signs passes its own verified load, inline and detached alike."""
    params = RepoParams(dist="bookworm", components=["main"], verify_gpg=True)
    storage = StorageFS(str(tmp_path))
    written = RootRelease(storage, params, gpg=_gnupg(homes["signer"]))
    written.setup(fields={"Date": "Sun, 08 Sep 2024 10:00:00 UTC"})
    written.save()

    loaded = RootRelease(storage, params, gpg=_gnupg(homes["signer"]))
    loaded.load()

    assert loaded.fields["Origin"] == "bookworm"
    assert sorted(loaded.root_digests) == ["InRelease", "Release", "Release.gpg"]


def test_release_signed_save_keeps_a_non_ascii_body_verified(
    homes: dict[str, Path], tmp_path: Path
) -> None:
    """Regression: the clearsigned output was decoded as latin-1 and re-encoded as UTF-8, so
    every non-ASCII byte of the `InRelease` body was doubled and its signature failed."""
    params = RepoParams(dist="bookworm", components=["main"], verify_gpg=True)
    storage = StorageFS(str(tmp_path))
    written = RootRelease(storage, params, gpg=_gnupg(homes["signer"]))
    written.setup(fields={"Date": "Sun, 08 Sep 2024 10:00:00 UTC"})
    written.fields["Description"] = "Dépôt"
    written.save()

    release = storage.get("dists/bookworm/Release")
    inrelease = storage.get("dists/bookworm/InRelease")
    assert "Description: Dépôt".encode() in release
    assert _gnupg(homes["signer"]).verify(inrelease) == canonical_text(release)

    loaded = RootRelease(storage, params, gpg=_gnupg(homes["signer"]))
    loaded.load()
    assert loaded.fields["Description"] == "Dépôt"


def test_release_save_with_a_wrong_passphrase_writes_no_inrelease(
    homes: dict[str, Path], tmp_path: Path
) -> None:
    """Regression: a failed clearsign returned its unsigned armor, saved as `InRelease`."""
    params = RepoParams(dist="bookworm", components=["main"], verify_gpg=True)
    release = RootRelease(StorageFS(str(tmp_path)), params, gpg=_gnupg(homes["locked"], "nope"))
    release.setup()

    with pytest.raises(ReleaseWriteException, match="GnuPG sign error"):
        release.save()

    assert not (tmp_path / "dists" / "bookworm" / "InRelease").exists()


def test_gnupg_verify_refuses_unsigned_text_before_the_armor(homes: dict[str, Path]) -> None:
    """gpg accepts a preamble before the armor; debkit refuses it before gpg runs."""
    gpg = _gnupg(homes["signer"])
    signed = gpg.sign(_DATA)

    with pytest.raises(GPGVerifyException, match="not in correct format"):
        gpg.verify(b"Unsigned: preamble\n" + signed)


def test_gnupg_verify_refuses_two_concatenated_signed_messages(homes: dict[str, Path]) -> None:
    """Data after the first signature is refused before gpg runs."""
    gpg = _gnupg(homes["signer"])
    signed = gpg.sign(_DATA)

    with pytest.raises(GPGVerifyException, match="unsigned data after"):
        gpg.verify(signed + signed)


def test_gnupg_verify_undoes_dash_escaping_gpg_applied(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["signer"])
    data = _DATA + b"-Dashed: line\n"
    signed = gpg.sign(data)
    assert b"\n- -Dashed: line\n" in signed

    assert gpg.verify(signed) == cleartext_body(signed) == data


@pytest.mark.parametrize("start", [b"-", b"From "])
def test_gnupg_signs_only_an_escaped_line_that_verifies(
    homes: dict[str, Path], start: bytes
) -> None:
    """Escaping adds two bytes to the line, and `verify` checks the message with them."""
    gpg = _gnupg(homes["signer"])
    longest = start.ljust(19_991, b"x") + b"\n"
    assert gpg.verify(gpg.sign(longest)) == longest

    with pytest.raises(PartlyVerifiedTextError, match="once signed"):
        gpg.sign(start.ljust(19_992, b"x") + b"\n")


def test_gnupg_verify_crlf_signed_message_returns_the_canonical_body(
    homes: dict[str, Path],
) -> None:
    """gpg hashes lines with CR stripped, so CRLF line ends keep the signature and the body."""
    gpg = _gnupg(homes["signer"])
    signed = gpg.sign(_DATA).replace(b"\n", b"\r\n")

    assert gpg.verify(signed) == _DATA


def test_release_load_refuses_a_release_signed_outside_the_keyring(
    homes: dict[str, Path], tmp_path: Path
) -> None:
    params = RepoParams(dist="bookworm", components=["main"], verify_gpg=True)
    storage = StorageFS(str(tmp_path))
    written = RootRelease(storage, params, gpg=_gnupg(homes["other"]))
    written.setup(fields={"Date": "Sun, 08 Sep 2024 10:00:00 UTC"})
    written.save()
    assert (tmp_path / "dists" / "bookworm" / "Release.gpg").exists()

    loaded = RootRelease(storage, params, gpg=_gnupg(homes["signer"]))

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        loaded.load()


def _without_checksum(signed: bytes) -> bytes:
    """Drop the armor checksum and name a `Version`, as Microsoft's signer does."""
    signed, dropped = re.subn(rb"\n=[A-Za-z0-9+/]{4}\n(?=-----END PGP SIG)", b"\n", signed)
    assert dropped == 1
    return signed.replace(_SIGNATURE_BEGIN + b"\n", _SIGNATURE_BEGIN + b"\nVersion: X v1.0\n")


def _load_root(root: Path, gpg: GnuPG, files: dict[str, bytes]) -> RootRelease:
    """Load a root Release holding `files`, every signature checked by `gpg`."""
    storage = StorageFS(str(root))
    for name, data in files.items():
        storage.put(f"dists/bookworm/{name}", data)
    release = RootRelease(
        storage, RepoParams(dist="bookworm", components=["main"], verify_gpg=True), gpg=gpg
    )
    release.load()
    return release


@pytest.mark.parametrize("beside_release_gpg", [True, False], ids=["pair", "inrelease-only"])
@pytest.mark.parametrize("shape", ["detached", "no-checksum"])
def test_release_load_verifies_an_inrelease_envelope_apt_accepts(
    homes: dict[str, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    shape: str,
    beside_release_gpg: bool,
) -> None:
    """Regression #51: gpg's own cleartext parser refuses the envelopes of Azul (a detached
    signature) and, before 2.4.9, Microsoft (no armor checksum), which apt accepts."""
    gpg = _gnupg(homes["signer"])
    if shape == "detached":
        inrelease = _envelope(_DATA, gpg.sign(_DATA, detach=True))
        assert gpg.gnupg.verify(inrelease, extra_args=VERIFY_ARGS).refusal()
        caplog.clear()  # python-gnupg logged that refusal
    else:
        # gpg 2.4.7 refuses this inline and 2.4.9 does not, so there is no control
        inrelease = _without_checksum(clearsign_unpadded(homes["signer"], _DATA + b"\n"))
    files = {"InRelease": inrelease}
    if beside_release_gpg:
        files |= {"Release": _DATA, "Release.gpg": gpg.sign(_DATA, detach=True)}

    with caplog.at_level(logging.WARNING, logger="debkit"):
        loaded = _load_root(tmp_path, gpg, files)

    assert loaded.fields["Origin"] == "debkit"
    assert not caplog.records


def test_release_load_refuses_an_untrusted_inrelease_beside_a_good_release_gpg(
    homes: dict[str, Path], tmp_path: Path
) -> None:
    """Regression #57: the pair loaded with a warning, and a sync replaced the good `InRelease` of
    its target with one apt refuses."""
    gpg = _gnupg(homes["signer"])
    files = {"Release": _DATA, "Release.gpg": gpg.sign(_DATA, detach=True)}
    _load_root(tmp_path, gpg, files)

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        _load_root(tmp_path, gpg, files | {"InRelease": _gnupg(homes["other"]).sign(_DATA)})


def test_gnupg_verify_refuses_an_old_signature_under_a_new_body(homes: dict[str, Path]) -> None:
    gpg = _gnupg(homes["signer"])
    old = gpg.sign(_DATA.replace(b"08 Sep", b"01 Sep"))
    new = gpg.sign(_DATA)
    assert gpg.verify(old) != gpg.verify(new) == _DATA

    pasted = new.partition(_SIGNATURE_BEGIN)[0] + b"".join(old.partition(_SIGNATURE_BEGIN)[1:])

    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(pasted)


@pytest.mark.parametrize(
    ("before", "junk"),
    [(b"\n=", b"\n!!!!"), (b"\n-----END PGP SIG", b"\njunk line")],
    ids=["in-the-data", "after-the-checksum"],
)
def test_gnupg_verify_refuses_a_junk_line_in_the_signature_armor(
    homes: dict[str, Path], before: bytes, junk: bytes
) -> None:
    """Regression #57: gpg skips the line and reports a good signature; apt refuses the file."""
    gpg = _gnupg(homes["signer"])
    head, _, armor = gpg.sign(_DATA).partition(_SIGNATURE_BEGIN)
    assert armor.count(before) == 1
    signed = head + _SIGNATURE_BEGIN + armor.replace(before, junk + before)
    assert gpg.gnupg.verify(signed, extra_args=VERIFY_ARGS).refusal() is None

    with pytest.raises(GPGVerifyException, match="not valid base64"):
        gpg.verify(signed)


@pytest.mark.parametrize("junk", [b"", b"!!!!\n"], ids=["plain", "junk-line"])
def test_gnupg_verify_refuses_a_second_armor_in_the_first(
    homes: dict[str, Path], tmp_path: Path, junk: bytes
) -> None:
    """gpg would find the inner armor by itself and skip its junk; apt refuses the file."""
    gpg = _gnupg(homes["signer"])
    head, _, armor = gpg.sign(_DATA).partition(_SIGNATURE_BEGIN)
    inner = _SIGNATURE_BEGIN + b"\n\n" + junk + armor.lstrip(b"\n")
    (tmp_path / "sig").write_bytes(inner)
    signed = _DATA.rstrip(b"\n")
    assert (
        gpg.gnupg.verify_data(str(tmp_path / "sig"), signed, extra_args=VERIFY_ARGS).refusal()
        is None
    )

    outer = b"\n\n" + base64.encodebytes(inner) + b"-----END PGP SIGNATURE-----\n"
    with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
        gpg.verify(head + _SIGNATURE_BEGIN + outer)


@pytest.fixture
def key_server(homes: dict[str, Path]) -> Iterator[str]:
    """A local HKP keyserver serving the outsider's public key; yields its `hkp://` URL."""
    key = export_public_key(homes["other"])

    class KeyServer(http.server.BaseHTTPRequestHandler):
        """Answers every lookup with the one armored key."""

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/pgp-keys")
            self.send_header("Content-Length", str(len(key)))
            self.end_headers()
            self.wfile.write(key)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeyServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"hkp://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _assert_only_the_options_refuse(signed: bytes, gpg_conf: str, extra_keys: bytes = b"") -> None:
    """`GnuPG` refuses `signed` in a fresh home with `gpg_conf`, where plain gpg verifies it.

    The plain gpg run on the same keyring is the positive control: without debkit's options the
    home does trust the signer, so the refusal is the options' doing, not an unreachable keyserver
    or a bad message.
    `extra_keys` go into the home's `extra.gpg`, a keyring only `gpg_conf` can name.
    """
    # a failed sign returns nothing, which would fail the verify below for the wrong reason
    assert signed.startswith(b"-----BEGIN PGP SIGNED MESSAGE-----")
    with tempfile.TemporaryDirectory(prefix="dkgpg") as root:
        home = Path(root) / "h"
        try:
            make_gpg_home(home, "verifier")
            if extra_keys:
                import_keys(home, "extra.gpg", extra_keys)
            (home / "gpg.conf").write_text(gpg_conf)
            keyring = (home / KEYRING).read_bytes()

            with pytest.raises(GPGVerifyException, match=_BAD_SIGNATURE):
                _gnupg(home).verify(signed)

            assert (home / KEYRING).read_bytes() == keyring
            probe = gnupg.GPG(gnupghome=str(home), keyring=KEYRING).verify(signed)
            assert probe.valid, probe.stderr
        finally:
            stop_gpg_agent(home)


def test_gnupg_verify_never_retrieves_a_missing_signer_key(
    homes: dict[str, Path], key_server: str
) -> None:
    """Regression: a home's `auto-key-retrieve` imported the signer's key and verified it."""
    signed = _gnupg(homes["other"]).sign(_DATA)

    _assert_only_the_options_refuse(signed, f"keyserver {key_server}\nauto-key-retrieve\n")


def test_gnupg_verify_never_imports_a_key_the_signature_carries(homes: dict[str, Path]) -> None:
    """Regression: a home's `auto-key-import` trusted a signer whose key the message embeds."""
    signed = sign_with_key_block(homes["other"], _DATA)

    _assert_only_the_options_refuse(signed, "auto-key-import\n")


@pytest.mark.parametrize("option", ["keyring", "primary-keyring"])
def test_gnupg_verify_ignores_a_keyring_the_home_gpg_conf_adds(
    homes: dict[str, Path], option: str
) -> None:
    """Regression: a keyring a home's `gpg.conf` named authenticated its keys too."""
    signed = _gnupg(homes["other"]).sign(_DATA)

    _assert_only_the_options_refuse(
        signed, f"{option} extra.gpg\n", extra_keys=export_public_key(homes["other"])
    )
