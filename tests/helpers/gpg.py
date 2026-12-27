"""Throwaway GnuPG homes for tests that run the real gpg binary.

Each home holds one generated ed25519 signing key and a `trustedkeys.gpg` keyring with its public
half, the layout `GnuPG` opens → [TESTING.md](../../TESTING.md#harness-and-gates). A home never
touches the user's own.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from helpers.binaries import requires_binary

KEYRING = "trustedkeys.gpg"
# a frozen past clock, so a key can sign, then expire or be revoked before a test verifies
CREATED_AT = "20241207T120000!"
SIGNED_AT = "20241207T130000!"

requires_gpg = requires_binary("gpg")


def _gpg(home: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["gpg", "--homedir", str(home), "--batch", *args],
        input=data,
        check=True,
        capture_output=True,
    ).stdout


def make_gpg_home(home: Path, name: str, passphrase: str = "", at: str | None = None) -> Path:
    """Create `home` with one signing key for `name`, locked by `passphrase` when given, and
    created at the frozen gpg clock `at` when given.

    The agent caches no passphrase, so a wrong one fails even after a right one.
    """
    home.mkdir(mode=0o700, parents=True)
    (home / "gpg-agent.conf").write_text(
        "allow-loopback-pinentry\ndefault-cache-ttl 0\nmax-cache-ttl 0\n"
    )
    return add_signing_key(home, name, passphrase, at=at)


def add_signing_key(
    home: Path, name: str, passphrase: str = "", expire: str = "never", at: str | None = None
) -> Path:
    """Generate another signing key for `name` in `home` and trust every key it holds.

    `expire` is gpg's expiry, as `1d`; `at` a frozen gpg clock the key is created at.
    """
    clock = ["--faked-system-time", at] if at else []
    _gpg(
        home,
        *clock,
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        passphrase,
        "--quick-gen-key",
        f"debkit {name} <{name}@example.invalid>",
        "ed25519",
        "sign",
        expire,
    )
    _gpg(
        home, "--no-default-keyring", "--keyring", KEYRING, "--import", data=_gpg(home, "--export")
    )
    return home


def export_public_key(home: Path, *names: str) -> bytes:
    """The armored public keys `home` holds, as a keyserver would serve them; `names` limit them."""
    return _gpg(home, "--armor", "--export", *names)


def import_keys(home: Path, keyring: str, keys: bytes) -> None:
    """Import armored `keys` into the keyring file `keyring` of `home`."""
    _gpg(home, "--no-default-keyring", "--keyring", keyring, "--import", data=keys)


def sign_with_key_block(home: Path, data: bytes) -> bytes:
    """Clearsign `data` with the key of `home`, embedding that key in the signature.

    The gpg CLI exits non-zero when it creates no signature, so a failed sign fails here.
    """
    return _gpg(home, "--clearsign", "--include-key-block", data=data)


def clearsign_unpadded(home: Path, data: bytes) -> bytes:
    """Clearsign `data` so that the signature's base64 ends without `=` padding, as Microsoft's
    does: a notation varies the signature's length."""
    for length in range(12):
        notation = f"n@example.invalid={'x' * length}"
        signed = _gpg(home, "--clearsign", "--sig-notation", notation, data=data)
        if b"=\n=" not in signed:
            return signed
    raise AssertionError("no unpadded signature")


def clearsign_with_keys(home: Path, data: bytes, *names: str, at: str | None = None) -> bytes:
    """Clearsign `data` once with each key of `home` that `names` names, in that order.

    `at` is a frozen gpg clock to sign at.
    """
    clock = ["--faked-system-time", at] if at else []
    users = [arg for name in names for arg in ("--local-user", name)]
    return _gpg(home, *clock, "--clearsign", *users, data=data)


def revoke_key(home: Path, name: str) -> None:
    """Revoke the key of `name` in `home` with the certificate gpg wrote when it made the key."""
    listing = _gpg(home, "--with-colons", "--list-keys", name).decode().splitlines()
    fingerprint = next(line for line in listing if line.startswith("fpr")).split(":")[9]
    certificate = (home / "openpgp-revocs.d" / f"{fingerprint}.rev").read_bytes()
    # gpg writes the armor line behind a `:`, so the certificate is not imported by accident
    _gpg(home, "--import", data=certificate.replace(b":-----BEGIN", b"-----BEGIN"))


def stop_gpg_agent(home: Path) -> None:
    """Stop the agent and dirmngr `home` started, so no process outlives the test session."""
    subprocess.run(
        ["gpgconf", "--homedir", str(home), "--kill", "all"], check=False, capture_output=True
    )
