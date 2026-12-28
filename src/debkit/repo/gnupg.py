"""GnuPG signatures verify / create."""

from __future__ import annotations

import binascii
import logging
import os
import re
import tempfile

import gnupg

from debkit._env import child_env

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


CLEARSIGN_BEGIN = "-----BEGIN PGP SIGNED MESSAGE-----"
SIGNATURE_BEGIN = "-----BEGIN PGP SIGNATURE-----"
SIGNATURE_END = "-----END PGP SIGNATURE-----"
CLEARSIGN_HEADER_RE = re.compile(r"[A-Za-z]+: ")
# Signature headers are only dropped, so any name goes, as `X-Note` or `Key2`, which apt accepts
SIGNATURE_HEADER_RE = re.compile(r"[^:]+: ")
# the optional CRC-24 that ends an armor; Microsoft's signatures have none
ARMOR_CHECKSUM_RE = re.compile(r"=[A-Za-z0-9+/]{4}")
# No gpg run fetches, locates, or imports a key, whatever a config file says; for verify this
# backs up `VERIFY_ARGS`, which already skips gpg.conf -> [CRYPTO.md](CRYPTO.md#gpg).
GPG_OPTIONS = ("--no-auto-key-retrieve", "--no-auto-key-locate", "--no-auto-key-import")
# Verify reads no gpg.conf, whose `keyring` lines would add keys that authenticate; signing still
# reads it for `default-key` -> [CRYPTO.md](CRYPTO.md#gpg).
# Status lines go to stdout, away from the log on stderr, which quotes text of the signature; the
# last `--status-fd` wins over the one python-gnupg passes. Not for signing, whose output is there.
VERIFY_ARGS = ("--no-options", "--status-fd", "1")

# Under a text signature gpg hashes this many bytes of a line and ignores the rest: `MAX_LINELEN`
# in its g10/textfilter.c, less its own line end -> [CRYPTO.md](CRYPTO.md#gpg)
MAX_SIGNED_LINE = 19_993
# It also drops NUL and CR from a line's end, and a CR may stand for a line end to a reader. Both
# are refused anywhere in a line, though gpg signs one that other text follows
_PARTLY_VERIFIED_BYTES_RE = re.compile(rb"\x00|\r(?!\n)")


# gpg reports exactly one of these for each signature it checks
_SIGNATURE_VERDICTS = frozenset({"GOODSIG", "BADSIG", "EXPSIG", "EXPKEYSIG", "REVKEYSIG", "ERRSIG"})
# a bad signature, or signature input gpg could not read as it expected, refuses the message
# even beside a good signature; not `FAILURE`, which gpg also reports for a missing key
_REFUSING_STATUSES = frozenset({"BADSIG", "NODATA", "UNEXPECTED", "ERROR"})
_STATUS_PREFIX = "[GNUPG:] "


class _Verify(gnupg.Verify):  # type: ignore[misc]  # python-gnupg ships no types
    """The verdict of a verify run with `VERIFY_ARGS`, read from gpg's stdout.

    python-gnupg reads status lines from stderr, where gpg's log quotes text of an unverified
    signature, and ends a line at more bytes than gpg escapes, so a signature could forge one
    -> [CRYPTO.md](CRYPTO.md#gpg). The inherited `valid`, `username` and `bool()` carry no verdict;
    read `refusal`.

    Attributes:
        data: What gpg wrote to stdout, set by python-gnupg.
    """

    data: bytes = b""

    def handle_status(self, key: str, value: str) -> None:
        """Ignore a status line python-gnupg found on stderr, where only a signature forges one.

        The override is needed: python-gnupg's own handler would set `valid` from the line, or
        raise on a malformed one in the thread that drains stderr, and gpg then blocks forever
        once that pipe is full.
        """

    @property
    def statuses(self) -> list[tuple[str, str]]:
        """Each status keyword and its value, in gpg's order."""
        # only at `\n`, the line end gpg escapes in a value; `splitlines` splits at more
        lines = self.data.decode("latin-1").split("\n")
        reported = [
            line.removeprefix(_STATUS_PREFIX) for line in lines if line.startswith(_STATUS_PREFIX)
        ]
        return [(key, value) for key, _, value in (line.partition(" ") for line in reported)]

    def good_signers(self) -> list[str]:
        """The user IDs of the good signatures, in gpg's order."""
        # a GOODSIG value is `<long key ID> <user ID>`
        return [value.partition(" ")[2] for key, value in self.statuses if key == "GOODSIG"]

    def refusal(self) -> str | None:
        """Why gpg's report verifies nothing; None when it verifies.

        A signature by a key outside the trusted keyring, by an expired or revoked key, or an
        expired signature is not good, yet does not cancel a good one -> [CRYPTO.md](CRYPTO.md#gpg).
        """
        refusing = [key for key, _ in self.statuses if key in _REFUSING_STATUSES]
        if refusing:
            return ", ".join(refusing)
        if not self.good_signers():
            verdicts = [key for key, _ in self.statuses if key in _SIGNATURE_VERDICTS]
            return f"no good signature among {', '.join(verdicts) or 'none'}"
        return None


class GPGVerifyException(Exception):
    """Exception raised for errors in verify the repository via GPG or checksum."""

    def __init__(self, message: str) -> None:
        """Initialize with error message."""
        super().__init__(f"Repo verify: {message}")


def _refuse_partly_verified_text(data: bytes) -> None:
    """Refuse text of which gpg may hash only a part and still report a good signature.

    Args:
        data: The text a signature is checked over, or a whole cleartext signed message.

    Raises:
        GPGVerifyException: A line is longer than `MAX_SIGNED_LINE`, or the text holds a NUL or a
            CR that does not end a line.
    """
    # not one regex: a bounded repeat is quadratic on crafted input, and this runs before gpg
    if any(len(line) > MAX_SIGNED_LINE for line in data.split(b"\n")):
        raise GPGVerifyException("Signed file has a line longer than gpg verifies.")
    if _PARTLY_VERIFIED_BYTES_RE.search(data):
        raise GPGVerifyException("Signed file has a NUL or a stray CR, which gpg may not verify.")


def _split_cleartext(data: bytes) -> tuple[bytes, list[str]]:
    """Split a cleartext signed message into its signed text and its signature armor.

    A signature covers only the body between the message headers and the signature, each line
    with trailing spaces, tabs and CR stripped. Every line is canonicalized the same way before
    parsing, so no unsigned byte reaches the caller and nothing may follow the signature
    -> [CRYPTO.md](CRYPTO.md#gpg).

    Args:
        data: Signed message

    Raises:
        GPGVerifyException: Signed message is not in correct format, has invalid
            headers, an unescaped dash line, or data after the signature.

    Returns:
        The text the signature covers, dash-escaping undone, trailing empty lines kept and no
        newline after the last line, and the lines inside the signature armor.
    """
    # latin-1 maps every byte to one character and back, so no input fails to decode
    lines = [line.rstrip(" \t\r") for line in data.decode("latin-1").split("\n")]
    if lines[0] != CLEARSIGN_BEGIN:
        raise GPGVerifyException("Signed message is not in correct format.")

    try:
        body_start = lines.index("", 1) + 1
        sig_start = lines.index(SIGNATURE_BEGIN, body_start)
        sig_end = lines.index(SIGNATURE_END, sig_start + 1)
    except ValueError:
        raise GPGVerifyException("Signed message is not in correct format.") from None

    if not all(CLEARSIGN_HEADER_RE.match(line) for line in lines[1 : body_start - 1]):
        raise GPGVerifyException("Signed message has invalid headers.")
    if any(line.strip() for line in lines[sig_end + 1 :]):
        raise GPGVerifyException("Signed message has unsigned data after the signature.")

    body: list[str] = []
    for line in lines[body_start:sig_start]:
        if line.startswith("- "):
            line = line[2:]
        elif line.startswith("-"):
            raise GPGVerifyException("Signed message has an unescaped dash line.")
        body.append(line)

    # the newline before the signature armor is not signed, an empty line before it is
    return "\n".join(body).encode("latin-1"), lines[sig_start + 1 : sig_end]


def _decode_armor(lines: list[str]) -> bytes:
    """Decode the lines inside a signature armor, refusing junk that gpg would skip.

    gpg skips characters that are not base64 and any text after the checksum, and apt then
    refuses the file gpg accepted -> [CRYPTO.md](CRYPTO.md#gpg).

    Args:
        lines: The lines between the BEGIN and END lines, trailing whitespace stripped.

    Raises:
        GPGVerifyException: The armor has an invalid header, no empty line before its data, or
            data that is not base64.

    Returns:
        The binary signature.
    """
    try:
        data_start = lines.index("") + 1
    except ValueError:
        raise GPGVerifyException("Signature armor is not in correct format.") from None
    if not all(SIGNATURE_HEADER_RE.match(line) for line in lines[: data_start - 1]):
        raise GPGVerifyException("Signature armor has invalid headers.")

    encoded = [line for line in lines[data_start:] if line]
    # its value is not checked: the signature itself authenticates the content
    if encoded and ARMOR_CHECKSUM_RE.fullmatch(encoded[-1]):
        encoded.pop()
    try:
        return binascii.a2b_base64("".join(encoded).encode("latin-1"), strict_mode=True)
    except binascii.Error:
        raise GPGVerifyException("Signature armor is not valid base64.") from None


def cleartext_body(data: bytes) -> bytes:
    """Get the signed body of a cleartext signed message without checking its signature.

    Works on bytes like `canonical_text`, so the body keeps its encoding and each
    caller decodes it as it decodes an unsigned file.

    Args:
        data: Signed message

    Raises:
        GPGVerifyException: The message is malformed -> `_split_cleartext`.

    Returns:
        The canonical signed body, dash-escaping undone, trailing empty lines dropped, each
        line ending in a newline.
    """
    signed, _ = _split_cleartext(data)
    return canonical_text(signed)


def canonical_text(data: bytes) -> bytes:
    """Canonicalize text the way `cleartext_body` returns a signed body.

    Trailing spaces, tabs and CR are stripped from every line and each line ends in a
    newline, so a detached `Release` compares equal to the body of an `InRelease`
    clearsigned from it -> [CRYPTO.md](CRYPTO.md#gpg). Works on bytes, so a Release in
    any ASCII-compatible encoding compares alike.

    Args:
        data: Text to canonicalize.

    Returns:
        The canonical text, trailing empty lines dropped, each line ending in a newline.
    """
    lines = [line.rstrip(b" \t\r") for line in data.split(b"\n")]
    # trailing empty lines carry nothing in a deb822 file -> [CRYPTO.md](CRYPTO.md#gpg)
    while lines and not lines[-1]:
        lines.pop()
    return b"".join(line + b"\n" for line in lines)


class GnuPG:
    """Object for GPG signatures operations.

    Attributes:
        gnupg: The python-gnupg `GPG` object.
        passphrase: The passphrase for the signing key; None when empty.
        sign_key: The key that signs, a fingerprint, key ID, or user ID; None leaves the
            choice to gpg.
    """

    def __init__(
        self, home: str, keyring: str, passphrase: str | None, sign_key: str | None = None
    ) -> None:
        """Open the keyring `keyring` in the GnuPG home `home`.

        Args:
            home: GnuPG home directory; a leading `~` is expanded, as a shell would.
            keyring: Keyring file, relative to `home`.
            passphrase: Passphrase of the signing key; empty or None sends none.
            sign_key: The key that signs; empty or None leaves the choice to gpg
                -> [CRYPTO.md](CRYPTO.md#gpg).

        Raises:
            GPGVerifyException: If the keyring cannot be opened or the gpg binary cannot be run.
        """
        try:
            self.gnupg = gnupg.GPG(
                gnupghome=os.path.expanduser(home),
                keyring=keyring,
                options=list(GPG_OPTIONS),
                env=child_env(),
            )
        except ValueError as exc:
            raise GPGVerifyException(f"Keyring error. {exc}") from exc
        except OSError as exc:
            raise GPGVerifyException(f"Cannot run gpg; is GnuPG installed? {exc}") from exc
        # per instance: the class attribute is python-gnupg's own, shared by every `GPG`
        self.gnupg.result_map = {**self.gnupg.result_map, "verify": _Verify}

        # An empty string would make python-gnupg pass `--passphrase-fd 0` without writing a
        # passphrase, so gpg reads the first line of the signed data as one and drops it.
        self.passphrase: str | None = passphrase or None
        self.sign_key: str | None = sign_key or None

    def verify(self, data: bytes, detach_sign: bytes | None = None) -> bytes:
        """Verify a GPG signature.

        An inline signature is verified as a detached one over the text it covers, as apt does:
        gpg's own cleartext parser refuses files apt accepts and accepts files apt refuses
        -> [CRYPTO.md](CRYPTO.md#gpg).

        Args:
            data: Signed data, or without `detach_sign` a cleartext signed message (`InRelease`).
            detach_sign: Detached signature. Defaults to None.

        Raises:
            GPGVerifyException: The signature does not verify, the message is malformed, or gpg may
                not verify the text whole.

        Returns:
            `data`, or the body of a cleartext signed message as `cleartext_body` returns it.
        """
        # the whole message, not only its signed text: splitting strips a CR that apt may refuse
        _refuse_partly_verified_text(data)
        if detach_sign is not None:
            self._verify_detached(data, detach_sign)
            return data

        signed, armor = _split_cleartext(data)
        # decoded here, so gpg must not look for a second armor, which it decodes leniently
        self._verify_detached(signed, _decode_armor(armor), "--no-armor")
        return canonical_text(signed)

    def _verify_detached(self, data: bytes, signature: bytes, *options: str) -> None:
        """Verify a detached signature with gpg.

        Args:
            data: The signed data, which `_refuse_partly_verified_text` must have passed.
            signature: The signature, armored or binary; gpg detects which.
            options: gpg options beside `VERIFY_ARGS`, as `--no-armor` to accept only a binary
                signature.

        Raises:
            GPGVerifyException: The signature does not verify.
        """
        # python-gnupg's `verify_data` reads the detached signature from a path, so it is
        # staged in a file closed before gpg opens it and removed when the context exits,
        # a failed write included
        with tempfile.NamedTemporaryFile(suffix=".gpg", delete_on_close=False) as tmp:
            tmp.write(signature)
            tmp.close()
            try:
                verified = self.gnupg.verify_data(
                    tmp.name, data, extra_args=[*VERIFY_ARGS, *options]
                )
            except AttributeError as exc:
                raise GPGVerifyException("GPG gnupg_home data error.") from exc
            except BrokenPipeError as exc:
                # gpg exits before it reads the data when it cannot read the signature
                raise GPGVerifyException("GPG not valid signature!") from exc

        # any good signature verifies, whichever order gpg reports them in
        reason = verified.refusal()
        if reason:
            # the `gnupg` logger is held quiet at debug, so the reason is logged here
            logger.debug("gpg verification failed: %s", reason)
            raise GPGVerifyException("GPG not valid signature!")

        logger.info("GPG verified. Signed by %s", ", ".join(verified.good_signers()))

    def sign(self, data: bytes, detach: bool = False) -> bytes:
        """Create GPG signature.

        Args:
            data: Data to sign.
            detach: Detach signature. Defaults to False.

        Raises:
            GPGVerifyException: `verify` would refuse the text, so it is not signed.

        Returns:
            The signature as gpg wrote it, bytes so a clearsigned body keeps the encoding it
            was signed in; empty when gpg created none, e.g. on a wrong passphrase.
        """
        # gpg would sign it, cutting an overlong line in the clearsigned copy
        _refuse_partly_verified_text(data)
        if detach:
            logger.info("Generate detached GPG signature.")
        else:
            logger.info("Generate GPG signed data.")

        # python-gnupg's `keyid` is gpg's `--default-key`, which falls back to another key when
        # the named one is unusable; `--local-user` signs with that key or with none
        extra_args = ["--local-user", self.sign_key] if self.sign_key else None
        signed_data = self.gnupg.sign(
            data, detach=detach, passphrase=self.passphrase, extra_args=extra_args
        )
        # a failed clearsign still prints the armor header and body, so the text alone does
        # not tell a signature; python-gnupg is true only once gpg reported one created
        if not signed_data:
            logger.debug("gpg created no signature: %s", getattr(signed_data, "status", None))
            return b""
        # `str()` would decode with python-gnupg's latin-1 default, and an encode back to UTF-8
        # then changes every non-ASCII byte of the signed body
        data_out: bytes = signed_data.data
        return data_out
