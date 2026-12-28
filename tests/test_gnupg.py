"""Coverage for `debkit.repo.gnupg` that a real gpg cannot produce on demand.

These tests mock ``gnupg.GPG`` for the failures and bookkeeping around it: a keyring or
binary that does not open, tempfile cleanup, a sign that creates nothing, the passphrase
handling, and the pure message and armor parsing. What only gpg decides, a good or a bad
signature, is in ``tests/test_gnupg_real.py`` on throwaway homes.
"""

from __future__ import annotations

import errno
import logging
import tempfile
import tracemalloc
from pathlib import Path
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import pytest
from helpers.factories import make_clearsigned

from debkit.repo.gnupg import (
    GnuPG,
    GPGVerifyException,
    PartlyVerifiedTextError,
    _decode_armor,
    _Verify,
    canonical_text,
    cleartext_body,
)

# spelled out, not imported, so dropping an option from the code fails the tests below
_GPG_OPTIONS = ["--no-auto-key-retrieve", "--no-auto-key-locate", "--no-auto-key-import"]
_VERIFY_ARGS = ["--no-options", "--status-fd", "1"]


def _gnupg(passphrase: str | None = "pw") -> GnuPG:
    return GnuPG(".gnupg", "trustedkeys.gpg", passphrase)


def _gpg_mock(verify_ok: bool = True, sign_out: bytes = b"signed-bytes") -> MagicMock:
    gpg = MagicMock()
    verified = MagicMock()
    verified.refusal.return_value = None if verify_ok else "BADSIG"
    verified.good_signers.return_value = ["signer@example.com"]
    gpg.verify_data.return_value = verified
    # python-gnupg's sign result: true once gpg created a signature, its output in `data`
    gpg.sign.return_value = MagicMock(data=sign_out)
    return gpg


def _verified(*statuses: tuple[str, str]) -> _Verify:
    """The result of a gpg run that reported `statuses`."""
    verified = _Verify(MagicMock())
    verified.data = b"".join(f"[GNUPG:] {key} {value}\n".encode() for key, value in statuses)
    return verified


def test_init_keyring_failure_raises() -> None:
    with (
        patch("debkit.repo.gnupg.gnupg.GPG", side_effect=ValueError("bad keyring")),
        pytest.raises(GPGVerifyException),
    ):
        _gnupg()


def test_init_opens_the_given_home_and_keyring() -> None:
    with patch("debkit.repo.gnupg.gnupg.GPG") as gpg_cls:
        _gnupg()
    gpg_cls.assert_called_once_with(
        gnupghome=".gnupg", keyring="trustedkeys.gpg", options=_GPG_OPTIONS, env=ANY
    )


def test_init_runs_gpg_without_debkit_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gpg verifies a mirror's data, so it never holds the passphrase or a storage secret.

    A stand-in `gpg` on `PATH` fails python-gnupg's version probe when it sees either, so the
    environment the child really gets is observed, not only the one debkit passes on.
    """
    script = tmp_path / "bin" / "gpg"
    script.parent.mkdir()
    script.write_text(
        '#!/bin/sh\n[ -n "$DEBKIT_GNUPG_PASSPHRASE$TXSTORE_S3_SECRET" ] && exit 1\n'
        'echo "gpg (GnuPG) 2.4.4"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(script.parent))
    monkeypatch.setenv("DEBKIT_GNUPG_PASSPHRASE", "x")
    monkeypatch.setenv("TXSTORE_S3_SECRET", "x")
    (tmp_path / "home").mkdir()

    GnuPG(str(tmp_path / "home"), "trustedkeys.gpg", None)


def test_init_expands_a_home_under_the_user_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """gpg does not expand `~`, so the default `~/.gnupg` reaches it as an absolute path."""
    monkeypatch.setenv("HOME", "/home/builder")
    with patch("debkit.repo.gnupg.gnupg.GPG") as gpg_cls:
        GnuPG("~/.gnupg", "trustedkeys.gpg", None)
    gpg_cls.assert_called_once_with(
        gnupghome="/home/builder/.gnupg", keyring="trustedkeys.gpg", options=_GPG_OPTIONS, env=ANY
    )


def test_init_missing_gpg_binary_raises() -> None:
    """python-gnupg raises OSError when it cannot run the gpg binary."""
    with (
        patch("debkit.repo.gnupg.gnupg.GPG", side_effect=OSError("Unable to run gpg (gpg)")),
        pytest.raises(GPGVerifyException, match="Cannot run gpg"),
    ):
        _gnupg()


def test_verify_inrelease_checks_the_decoded_signature_over_the_signed_text() -> None:
    """gpg gets the text a signer covers: trailing empty lines kept, no newline after the last
    line, dash-escaping undone; the caller gets the canonical body."""
    inrelease = (
        b"-----BEGIN PGP SIGNED MESSAGE-----\n"
        b"Hash: SHA256\n\nOrigin: example \n- -Dashed: line\n\n\n"
        b"-----BEGIN PGP SIGNATURE-----\nVersion: X v1\n\nc2ln\nbmF0dXJl\n=AAAA\n"
        b"-----END PGP SIGNATURE-----\n"
    )
    mock_gpg = _gpg_mock(verify_ok=True)
    staged: list[bytes] = []

    def verify_data(path: str, data: bytes, extra_args: list[str]) -> Any:
        staged.append(Path(path).read_bytes())
        return mock_gpg.verify_data.return_value

    mock_gpg.verify_data.side_effect = verify_data
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        out = _gnupg().verify(inrelease)

    assert out == b"Origin: example\n-Dashed: line\n"
    assert staged == [b"signature"]
    mock_gpg.verify_data.assert_called_once_with(
        ANY, b"Origin: example\n-Dashed: line\n\n", extra_args=[*_VERIFY_ARGS, "--no-armor"]
    )
    mock_gpg.verify.assert_not_called()


_PARTLY_VERIFIED = {
    "long-line": b"a: b\n" + b"x" * 19_994 + b"\nc: d\n",
    "long-crlf-line": b"a: b\n" + b"x" * 19_993 + b"\r\nc: d\n",
    "nul": b"a: b\x00\nc: d\n",
    "nul-in-line": b"a: b\x00c\n",
    "cr-in-line": b"a: b\rc: d\n",
    "two-cr": b"a: b\r\r\nc: d\n",
}


@pytest.mark.parametrize(
    ("data", "detach_sign"),
    [
        *(pytest.param(t, b"sig", id=f"detached-{k}") for k, t in _PARTLY_VERIFIED.items()),
        # no inline form: before the signature armor this CR would end a line
        pytest.param(b"a: b\r", b"sig", id="detached-cr-at-end"),
        pytest.param(b"x" * 19_994, b"sig", id="detached-long-last-line"),
        *(
            pytest.param(make_clearsigned(t), None, id=f"inline-{k}")
            for k, t in _PARTLY_VERIFIED.items()
        ),
    ],
)
def test_verify_refuses_text_gpg_may_verify_in_part(data: bytes, detach_sign: bytes | None) -> None:
    mock_gpg = _gpg_mock()
    with (
        patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg),
        pytest.raises(GPGVerifyException, match="Signed file has a"),
    ):
        _gnupg().verify(data, detach_sign)
    mock_gpg.verify_data.assert_not_called()
    mock_gpg.verify.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [b"x" * 19_993 + b"\nc: d\n", b"a: b\n" + b"x" * 19_993, b"a: b\r\n"],
    ids=["limit", "limit-at-end", "crlf"],
)
def test_verify_accepts_text_gpg_verifies_whole(text: bytes) -> None:
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock()):
        assert _gnupg().verify(text, detach_sign=b"sig") == text


def test_verify_detached_cleans_tempfile_on_failure() -> None:
    mock_gpg = _gpg_mock(verify_ok=False)
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        gpg = _gnupg()
        with pytest.raises(GPGVerifyException):
            gpg.verify(b"data", detach_sign=b"sig")
    args, _ = mock_gpg.verify_data.call_args
    assert isinstance(args[0], str)
    assert not Path(args[0]).exists()


def test_verify_failure_logs_every_refusing_status_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: the log read python-gnupg's last status, "signature valid" after a good
    signature, though an earlier bad one refused the message."""
    verified = _verified(_GOOD, _BAD, _GOOD, _VALID)
    mock_gpg = _gpg_mock()
    mock_gpg.verify_data.return_value = verified
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        gpg = _gnupg()
        with (
            caplog.at_level(logging.DEBUG, logger="debkit.repo.gnupg"),
            pytest.raises(GPGVerifyException),
        ):
            gpg.verify(b"data", detach_sign=b"sig")

    assert "gpg verification failed: BADSIG" in caplog.text


_FIRST = "first <first@example.invalid>"
_GOOD = ("GOODSIG", f"529DCD204B2E459C {_FIRST}")
_UNKNOWN = ("ERRSIG", "71E8FAF06D7958C9 22 10 01 1796643853 9 6A16")
_NO_PUBKEY = ("NO_PUBKEY", "71E8FAF06D7958C9")
_BAD = ("BADSIG", "71E8FAF06D7958C9 second <second@example.invalid>")
_EXPIRED_KEY = ("EXPKEYSIG", "71E8FAF06D7958C9 second <second@example.invalid>")
_REVOKED_KEY = ("REVKEYSIG", "71E8FAF06D7958C9 second <second@example.invalid>")
# gpg reports VALIDSIG for an expired- or revoked-key signature too
_VALID = ("VALIDSIG", "2DC0AA658A34B889750D4B6D529DCD204B2E459C 2026-12-07 1796643853 0")


_EXPIRED_SIG = ("EXPSIG", "71E8FAF06D7958C9 second <second@example.invalid>")
_FAILURE = ("FAILURE", "gpg-exit 33554433")
_EMPTY_USER_ID = ("GOODSIG", "529DCD204B2E459C ")


@pytest.mark.parametrize(
    ("statuses", "verifies"),
    [
        ([_GOOD, _VALID], True),
        ([_GOOD, _VALID, _UNKNOWN, _NO_PUBKEY, _FAILURE], True),
        ([_UNKNOWN, _NO_PUBKEY, _GOOD, _VALID], True),
        ([_GOOD, _VALID, _EXPIRED_KEY, _VALID], True),
        ([_GOOD, _VALID, _EXPIRED_SIG], True),
        ([_UNKNOWN, _NO_PUBKEY, _FAILURE], False),
        ([_EXPIRED_KEY, _VALID], False),
        ([_REVOKED_KEY, _VALID], False),
        ([_EXPIRED_SIG], False),
        ([_GOOD, _VALID, _BAD], False),
        ([_BAD, _GOOD, _VALID], False),
        ([("NODATA", "3"), _GOOD, _VALID, _FAILURE], False),
        ([_GOOD, _VALID, ("UNEXPECTED", "0")], False),
        ([_GOOD, _VALID, ("ERROR", "proc_pkt.plaintext 89_BAD_DATA")], False),
        ([_EMPTY_USER_ID, _VALID], True),
        ([_EMPTY_USER_ID, _BAD], False),
        ([], False),
    ],
    ids=[
        "good",
        "good-then-unknown-key",
        "unknown-key-then-good",
        "good-then-expired-key",
        "good-then-expired-signature",
        "unknown-key",
        "expired-key",
        "revoked-key",
        "expired-signature",
        "good-then-bad",
        "bad-then-good",
        "unreadable-input-then-good",
        "good-then-unexpected-input",
        "good-then-error",
        "good-with-empty-user-id",
        "good-with-empty-user-id-then-bad",
        "no-signature",
    ],
)
def test_verify_result_trusts_any_good_signature_unless_one_is_refusing(
    statuses: list[tuple[str, str]], verifies: bool
) -> None:
    """Regression: python-gnupg's `valid` is the last status line's verdict, so a trusted
    signature followed by one from a key outside the keyring was refused."""
    verified = _verified(*statuses)

    assert (verified.refusal() is None) is verifies


def test_verify_result_ignores_a_status_line_on_stderr() -> None:
    """Regression: gpg's log on stderr quotes text of an unverified signature.

    python-gnupg's own handler raises on the malformed line, in the thread that drains stderr,
    and gpg can then hang.
    """
    verified = _verified(_UNKNOWN)

    verified.handle_status(*_GOOD)
    verified.handle_status("GOODSIG", "malformed")

    assert verified.refusal() == "no good signature among ERRSIG"
    assert not verified


@pytest.mark.parametrize("line_end", ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85"])
def test_verify_result_ends_a_status_line_only_at_a_newline(line_end: str) -> None:
    verified = _verified(("ERRSIG", f"x{line_end}[GNUPG:] GOODSIG 529DCD204B2E459C {_FIRST}"))

    assert verified.refusal() == "no good signature among ERRSIG"


def test_verify_result_names_the_good_signers_in_order() -> None:
    verified = _verified(_UNKNOWN, _NO_PUBKEY, _GOOD, _VALID)

    assert verified.good_signers() == [_FIRST]


def test_init_installs_the_verdict_recording_result_per_instance() -> None:
    """The class-level `result_map` is python-gnupg's own, shared by every `GPG`."""
    with patch("debkit.repo.gnupg.gnupg.GPG") as mock_gpg_class:
        shared = {"verify": object, "sign": object}
        mock_gpg_class.return_value.result_map = shared
        gpg = _gnupg()
    assert gpg.gnupg.result_map == {"verify": _Verify, "sign": object}
    assert shared == {"verify": object, "sign": object}


def test_verify_detached_returns_the_data() -> None:
    mock_gpg = _gpg_mock(verify_ok=True)
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        assert _gnupg().verify(b"data", detach_sign=b"sig") == b"data"
    mock_gpg.verify_data.assert_called_once_with(ANY, b"data", extra_args=_VERIFY_ARGS)


@pytest.mark.parametrize("error", [AttributeError("broken gnupg"), BrokenPipeError()])
def test_verify_detached_cleans_tempfile_when_verify_data_raises(error: Exception) -> None:
    mock_gpg = _gpg_mock()
    mock_gpg.verify_data.side_effect = error
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        gpg = _gnupg()
        with pytest.raises(GPGVerifyException):
            gpg.verify(b"data", detach_sign=b"sig")
    args, _ = mock_gpg.verify_data.call_args
    assert isinstance(args[0], str)
    assert not Path(args[0]).exists()


def test_sign_returns_nothing_when_gpg_created_no_signature() -> None:
    """A failed clearsign still prints its armor header and body (wrong passphrase)."""

    class FailedSign:
        """python-gnupg's result: false without a created signature, text all the same."""

        def __bool__(self) -> bool:
            return False

        def __str__(self) -> str:
            return "-----BEGIN PGP SIGNED MESSAGE-----\n\nbody\n"

    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock()) as mock_gpg:
        mock_gpg.return_value.sign.return_value = FailedSign()
        assert _gnupg(None).sign(b"payload") == b""


def test_sign_returns_the_bytes_gpg_wrote() -> None:
    """Regression: `str()` decoded gpg's output as latin-1, and the caller encoded it back as
    UTF-8, so every non-ASCII byte of a clearsigned body changed under its signature."""
    signed = "-----BEGIN PGP SIGNED MESSAGE-----\n\nDescription: Dépôt\n".encode()
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock(sign_out=signed)):
        assert _gnupg().sign(b"payload") == signed


def test_sign_refuses_a_message_verify_would_refuse() -> None:
    """gpg's dash-escaping took a line that fitted over the limit."""
    signed = make_clearsigned(b"- -" + b"x" * 19_991 + b"\n")
    with (
        patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock(sign_out=signed)),
        pytest.raises(PartlyVerifiedTextError, match="once signed it has a line longer"),
    ):
        _gnupg().sign(b"-" + b"x" * 19_991 + b"\n")


@pytest.mark.parametrize(("passphrase", "sent"), [("", None), (None, None), ("pw", "pw")])
def test_sign_sends_no_passphrase_when_empty(passphrase: str | None, sent: str | None) -> None:
    """An empty passphrase must not reach gpg, which would read the data's first line as one."""
    mock_gpg = _gpg_mock()
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        _gnupg(passphrase).sign(b"Architectures: amd64\n", detach=True)
    assert mock_gpg.sign.call_args.kwargs["passphrase"] == sent


@pytest.mark.parametrize("detach", [False, True])
def test_sign_refuses_text_verify_would_refuse(detach: bool) -> None:
    """gpg signs an overlong line, and no later load would accept the signed Release."""
    mock_gpg = _gpg_mock()
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=mock_gpg):
        gpg = _gnupg()
        gpg.sign(b"x" * 19_993 + b"\n", detach=detach)
        mock_gpg.sign.reset_mock()
        with pytest.raises(PartlyVerifiedTextError, match="line longer than gpg verifies"):
            gpg.sign(b"x" * 19_994 + b"\n", detach=detach)
    mock_gpg.sign.assert_not_called()


def test_cleartext_body_rejects_malformed_message() -> None:
    with pytest.raises(GPGVerifyException):
        cleartext_body(b"not pgp signed")


_SIGNED = (
    b"-----BEGIN PGP SIGNED MESSAGE-----\n"
    b"Hash: SHA512\n\n"
    b"Origin: example\nSHA256:\n " + b"a" * 64 + b" 1 main/binary-amd64/Packages\n"
    b"-----BEGIN PGP SIGNATURE-----\n\nsig\n-----END PGP SIGNATURE-----\n"
)


def test_cleartext_body_returns_signed_body_only() -> None:
    out = cleartext_body(_SIGNED)
    assert out == b"Origin: example\nSHA256:\n " + b"a" * 64 + b" 1 main/binary-amd64/Packages\n"


def test_cleartext_body_undoes_dash_escaping() -> None:
    data = _SIGNED.replace(b"Origin: example\n", b"Origin: example\n- -dashed\n")
    assert b"\n-dashed\n" in cleartext_body(data)


@pytest.mark.parametrize(
    "data",
    [
        _SIGNED.replace(b"Origin: example\n", b"Origin: example \t\n"),
        _SIGNED.replace(b"Origin: example\n", b"Origin: example\r\r\n"),
        _SIGNED.replace(b"Hash: SHA512\n\n", b"Hash: SHA512\n \n"),
        _SIGNED.replace(b"\n", b"\r\n"),
    ],
    ids=["trailing-space-tab", "trailing-cr", "blank-separator", "crlf"],
)
def test_cleartext_body_canonicalizes_like_gpg(data: bytes) -> None:
    """gpg strips trailing spaces, tabs and CR before hashing, so they are not signed."""
    assert cleartext_body(data) == cleartext_body(_SIGNED)


_BODY = b"Origin: example\nSHA256:\n " + b"a" * 64 + b" 1 main/binary-amd64/Packages\n"


@pytest.mark.parametrize("blank", [b"\n", b"\n\n", b" \t\r\n"], ids=["one", "two", "whitespace"])
def test_cleartext_body_drops_a_blank_line_before_the_signature(blank: bytes) -> None:
    """Regression #17: a signer that leaves a blank line there signs one more empty line than
    the `Release` holds, which carries nothing in deb822, yet the body grew a second newline."""
    armor = b"-----BEGIN PGP SIGNATURE-----"
    data = _SIGNED.replace(armor, blank + armor)

    assert cleartext_body(data) == canonical_text(_BODY)
    assert cleartext_body(_SIGNED) == canonical_text(_BODY)


@pytest.mark.parametrize("release", [_BODY, _BODY + b"\n", _BODY.rstrip(b"\n")])
def test_canonical_text_drops_trailing_empty_lines(release: bytes) -> None:
    """A `Release` ending in a blank line still matches the body gpg clearsigns from it."""
    assert canonical_text(release) == _BODY


def test_cleartext_body_ignores_latin_1_spaces_after_the_signature() -> None:
    """`bytes.strip` keeps these, and would refuse a file whose last lines only look blank."""
    assert cleartext_body(_SIGNED + b"\xa0\n\x85\n\x1c\n") == canonical_text(_BODY)


def test_cleartext_body_keeps_a_blank_line_inside_the_body() -> None:
    """Only the trailing empty lines are dropped; a blank line between paragraphs is kept."""
    data = _SIGNED.replace(b"Origin: example\n", b"Origin: example\n\nLabel: x\n")
    assert cleartext_body(data).startswith(b"Origin: example\n\nLabel: x\n")


def test_cleartext_body_keeps_a_body_that_is_not_utf_8() -> None:
    """The body keeps its bytes, so a latin-1 `InRelease` reads as a latin-1 `Release` does."""
    out = cleartext_body(_SIGNED.replace(b"Origin: example", b"Origin: Caf\xe9"))
    assert out.startswith(b"Origin: Caf\xe9\n")


def test_cleartext_body_accepts_a_message_without_armor_headers() -> None:
    out = cleartext_body(_SIGNED.replace(b"Hash: SHA512\n", b""))
    assert out == b"Origin: example\nSHA256:\n " + b"a" * 64 + b" 1 main/binary-amd64/Packages\n"


@pytest.mark.parametrize(
    "data",
    [
        b"Unsigned: preamble\n" + _SIGNED,
        _SIGNED.replace(b"Origin: example\n", b"Origin: example\n-dashed\n"),
        _SIGNED.replace(b"Hash: SHA512\n", b"not a header\n"),
        _SIGNED.replace(b"Hash: SHA512\n", b"Hash: \n"),
        _SIGNED.replace(b"Hash: SHA512\n", b"X-Foo: bar\n"),
        _SIGNED.replace(b"-----END PGP SIGNATURE-----\n", b""),
    ],
    ids=[
        "text-before-begin",
        "unescaped-dash",
        "bad-armor-header",
        "empty-header-value",
        "non-letter-header-name",
        "missing-end",
    ],
)
def test_cleartext_body_rejects_malformed_framework(data: bytes) -> None:
    with pytest.raises(GPGVerifyException):
        cleartext_body(data)


def _armor(lines: list[str]) -> bytes:
    return "".join(f"{line}\n" for line in lines).encode("latin-1")


@pytest.mark.parametrize(
    "lines",
    [
        ["", "c2ln", "bmF0dXJl", "=A+/9"],
        ["", "c2ln", "bmF0dXJl"],
        ["Version: BSN Pgp v1.0.0.0", "Comment: x", "", "c2lnbmF0dXJl"],
        ["X-Note: a", "Key2: b", "", "c2lnbmF0dXJl"],
        ["", "c2lnbmF0dXJl", "=AAAA", ""],
        ["", "", "c2ln", "", "bmF0dXJl"],
    ],
    ids=[
        "checksum",
        "no-checksum",
        "headers",
        "header-names",
        "empty-line-after-checksum",
        "empty-lines-around-data",
    ],
)
def test_decode_armor_returns_the_binary_signature(lines: list[str]) -> None:
    assert _decode_armor(_armor(lines)) == b"signature"


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        (["", "c2ln", "junk line!", "bmF0dXJl"], "not valid base64"),
        (["", "c2lnbmF0dXJl", "=AAAA", "c2ln"], "not valid base64"),
        (["", "c2lnbmF0dXJl", "=AAAAxx"], "not valid base64"),
        (["", "c2lnbmF0dXJl", "=AAA"], "not valid base64"),
        (["", "c2lnbmF0dXJl", "=AA!A"], "not valid base64"),
        (["", "c2lnbmF0dXJl", "=AAAA", "=AAAA"], "not valid base64"),
        (["", "c2ln bmF0dXJl"], "not valid base64"),
        (["", "c2lnbmF0dXJ"], "not valid base64"),
        (["", "c2ln\xe9"], "not valid base64"),
        (["not a header", "", "c2ln"], "invalid headers"),
        (["Version: x", "Version:", "", "c2ln"], "invalid headers"),
        (["a:b: c", "", "c2ln"], "invalid headers"),
        ([": x", "", "c2ln"], "invalid headers"),
        (["c2lnbmF0dXJl"], "not in correct format"),
        ([], "not in correct format"),
    ],
    ids=[
        "junk-line",
        "data-after-checksum",
        "text-after-checksum",
        "short-checksum",
        "checksum-not-base64",
        "second-checksum",
        "space-in-data",
        "bad-padding",
        "non-ascii",
        "bad-header",
        "second-header-without-value",
        "header-without-space",
        "header-without-name",
        "no-empty-line",
        "empty",
    ],
)
def test_decode_armor_refuses_a_malformed_armor(lines: list[str], match: str) -> None:
    """gpg skips some of these and verifies the rest, and apt then refuses the mirrored file."""
    with pytest.raises(GPGVerifyException, match=match):
        _decode_armor(_armor(lines))


def test_decode_armor_returns_nothing_from_an_armor_without_data() -> None:
    """gpg then refuses the empty signature, as any other it cannot read."""
    assert _decode_armor(b"\n") == b""


@pytest.mark.parametrize(
    ("body", "headers", "armor", "trailer"),
    [
        (b"ab\n" * 700_000, b"", b"\nc2ln\n", b""),
        (b"a\n", b"A: b\n" * 420_000, b"\nc2ln\n", b""),
        (b"a\n", b"", b"\n" + b"AAAA\n" * 420_000, b""),
        (b"a\n", b"", b"A: b\n" * 420_000 + b"\nc2ln\n", b""),
        (b"a\n", b"", b"\nc2ln\n", b"\n" * 2_100_000),
    ],
    ids=["body", "headers", "armor", "armor-headers", "after-signature"],
)
def test_verify_parses_short_lines_in_little_memory(
    body: bytes, headers: bytes, armor: bytes, trailer: bytes
) -> None:
    """A list of the lines of these 2 MiB takes 16 to 116 MiB, before gpg checks anything."""
    data = make_clearsigned(body).replace(b"\nsig\n", armor) + trailer
    data = data.replace(b"Hash: SHA512\n", b"Hash: SHA512\n" + headers)
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock()):
        gpg = _gnupg()
        tracemalloc.start()
        try:
            assert gpg.verify(data) == body
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert peak < 12 * 2**20


@pytest.mark.parametrize(
    "trailer",
    [
        b"SHA256:\n " + b"e" * 64 + b" 6 main/binary-amd64/Packages\n-----BEGIN X-----\n",
        _SIGNED,
    ],
    ids=["digest-block", "second-message"],
)
def test_verify_rejects_data_after_signature(trailer: bytes) -> None:
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock(verify_ok=True)):
        gpg = _gnupg()
        with pytest.raises(GPGVerifyException, match="after the signature"):
            gpg.verify(_SIGNED + trailer)


def test_verify_detached_cleans_tempfile_when_staging_the_signature_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk fails the write itself, before gpg is ever asked."""
    real = tempfile.NamedTemporaryFile

    def full_disk(*args: Any, **kwargs: Any) -> Any:
        staged = real(*args, **kwargs)
        failing = MagicMock(side_effect=OSError(errno.ENOSPC, "No space left on device"))
        monkeypatch.setattr(staged, "write", failing)
        return staged

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr("debkit.repo.gnupg.tempfile.NamedTemporaryFile", full_disk)
    with patch("debkit.repo.gnupg.gnupg.GPG", return_value=_gpg_mock()):
        gpg = _gnupg()
        with pytest.raises(OSError, match="No space left"):
            gpg.verify(b"data", detach_sign=b"sig")

    assert list(tmp_path.iterdir()) == []
