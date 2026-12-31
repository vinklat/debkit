# Cryptography contract

Owns: GPG verification and signing, Debian hash blocks and which digests debkit trusts, checksum
verification order, Release freshness, and verification-failure behavior. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

Verification is on by default; skipping is explicit through the switches below.

## Verification switches

| Flag | Effect |
| -- | -- |
| `--skip-verify` | Disables TLS, GPG, and index and payload digest verification; GPG as under `--skip-verify-gpg`. An explicit `--changes-sha256` is still checked → [Verification failures](#verification-failures). |
| `--skip-verify`, `sync` | A stale index is still deleted → [VALIDATION.md](VALIDATION.md#index-selection). |
| `--skip-verify-gpg` | No `GnuPG` instance is created by action setup; Release signatures are not checked, and a root Release without `Release.gpg` or `InRelease` reads as-is, also when the storage refuses them → [GPG](#gpg). |
| `--skip-verify-gpg`, writing | Release signing is off too: `insert` and `remove` save the root `Release` unsigned and delete its old `InRelease` and `Release.gpg`, logging each, since both sign the previous content. |
| `--skip-verify` or `--skip-verify-gpg` | Every command that reads a repository logs a warning once per run; `log`, `revert`, and `prune` verify nothing and do not. |
| `--skip-verify-ssl` | `verify=False` on HTTP and S3 clients → [STORAGE.md](STORAGE.md#construction). |
| `--allow-redirects` | Only with every verification on, TLS included: the GPG, Release, and digest chain authenticates what a redirect served; the policy each storage gets → [STORAGE.md](STORAGE.md#construction). |
| `--allow-redirects` with any `--skip-verify*` | → usage error (Usage) |

Flag names and variables → [CONFIG.md](CONFIG.md#global-flags).

## GPG

Implemented by `GnuPG`, `cleartext_body`, and `canonical_text` in `repo/gnupg.py` over
`python-gnupg`; home and keyring → [CONFIG.md](CONFIG.md#global-flags).

| Operation | Behavior |
| -- | -- |
| `cleartext_body(data)` | The signed body of one cleartext message, without checking the signature: trailing spaces, tabs, and CR stripped from every line, each line newline-terminated, message headers dropped, dash-escaping undone. The signature covers nothing else. |
| Trailing empty lines | `canonical_text`, and so `cleartext_body`, drops them, though the signature covers them: they carry nothing in a deb822 file, so an `InRelease` whose signer left a blank line before `-----BEGIN PGP SIGNATURE-----` matches its `Release`. |
| Trailing empty lines and trust | Dropping only removes text, so no unsigned byte is added. |
| `cleartext_body` encoding | Works on bytes, so the body keeps its encoding. |
| `canonical_text(data)` | `data` with the line canonicalization of `cleartext_body`, so a detached `Release` compares with an `InRelease` body. |
| `verify(data)` | `InRelease` verification: its signature is decoded and verified as a detached one over the signed text, as apt does; returns `cleartext_body(data)`. gpg never parses the message, since its own cleartext parser refuses files apt accepts and accepts files apt refuses. |
| Signed text gpg gets from `verify(data)` | The body of `cleartext_body` with its trailing empty lines kept and no newline after the last line. |
| Signature armor in `verify(data)` | Decoded by debkit: optional `Name: value` headers with a non-empty value, an empty line, strict base64, and an optional checksum line, empty lines after the headers ignored; the checksum is `=` and four base64 characters, whose value is not checked, since the signature authenticates the content. |
| Decoded signature in `verify(data)` | gpg reads it as binary only (`--no-armor`), so one that is itself armored → `GPGVerifyException` (Read), as apt refuses it. |
| `verify(data, detach_sign)` | Detached `Release` + `Release.gpg` verification; returns `data`. The signature is staged in a `tempfile.NamedTemporaryFile` removed when its context exits, even when staging it fails, because `python-gnupg` needs a path on disk. |
| `Release.gpg` format in `verify(data, detach_sign)` | gpg reads it itself, armored or binary, and skips text around an armor and some junk inside it. apt may refuse such a file, but does not read it beside an `InRelease` that verifies, as in the nginx repository, whose `Release.gpg` is binary. |
| Root Release load | Fetches every root `Release`, `Release.gpg`, and `InRelease` present once and keeps their bytes and digests → [Verification order](#verification-order). |
| Root Release load, GPG verification on | Each of the inline and the detached form present must verify, and neither stands in for the other, since `sync` mirrors both and apt prefers `InRelease`. |
| Root Release load, `Release.gpg` without `Release` | Signs nothing: skipped with a warning, so it is neither fetched nor mirrored. |
| Root Release load, GPG verification on, neither `Release.gpg` nor `InRelease` present | → `ReleaseReadException` (Read). |
| Root Release load, a root file refused | One an `http://` or `https://` storage answers with 403 or 410 when probed is read as missing, with a warning, while the rows above and `--skip-verify-gpg` let the load go on without it; every signature found must still verify. |
| Root Release load, a needed root file refused | With neither `Release` nor `InRelease` found, or GPG verification on and no signature found, the refusal is raised, never reported as an empty or unsigned repository → `RepoReadException` (Read). |
| Root Release load, `InRelease` and `Release` both present | With GPG verification on, the `InRelease` body differs from `canonical_text` of the `Release` → `ChecksumException` (Distrustful): freshness reads one form, `sync` mirrors both, and apt prefers `InRelease`. |
| Signature mode | `RootRelease.signature_mode` is the one place the GPG switch and the `GnuPG` combine: `VERIFY_AND_SIGN` (switch on, `GnuPG` set), `READ_SIGNED_UNVERIFIED` (switch on, no `GnuPG`: the `sync` target), `OFF` (`--skip-verify-gpg`). |
| Root Release load in `READ_SIGNED_UNVERIFIED` or `OFF` | No signature file is required, and an `InRelease` it parses is read through `cleartext_body`, unverified; `READ_SIGNED_UNVERIFIED` parses `InRelease` over a `Release` without `Release.gpg`, as the verified source does. |
| Root Release save | Writes the layout's root `Release` from `indices_path()` whichever form the load read, then signs it into `InRelease` and `Release.gpg` or removes both; a per-component Release is never signed. |
| Root Release save in `READ_SIGNED_UNVERIFIED` | Nothing signs it, and an unsigned save would drop the signatures it was read with → `ReleaseWriteException` (Write), before anything is written. |
| Signing key | `--gnupg-sign-key` names it; unset, gpg picks `default-key` from the home's `gpg.conf`, else the first key in the trusted keyring whose secret the home holds. A key gpg cannot use creates no signature, refused as below. |
| `sign(data, detach=False)` | Returns the signature (inline or detached) used when writing Release metadata, as the bytes gpg wrote. |
| `sign` encoding | A clearsigned body keeps the encoding it was signed in. |
| `sign` creates no signature | Empty when gpg reports none created, as on a wrong passphrase, even though a failed clearsign prints its armor; `Release.save` refuses it → `ReleaseWriteException` (Write). |
| `sign`, text `verify` would refuse as partly verified | Refused before gpg runs, since no later load would accept it; `Release.save` → `ReleaseWriteException` (Write). |
| `sign`, a clearsigned message `verify` would refuse as partly verified | Refused after gpg ran, since escaping a line that starts with `-` or `From ` adds two bytes, which can take it over the limit; `Release.save` → `ReleaseWriteException` (Write). |
| Key retrieval | gpg runs with `--no-auto-key-retrieve`, `--no-auto-key-locate`, and `--no-auto-key-import`, so no gpg run fetches, locates, or imports a key, whatever a config file says; for verify they back up `--no-options` below. |
| Verify and `gpg.conf` | Verify runs with `--no-options`, so a `keyring` or `primary-keyring` line in the home's `gpg.conf` adds no key that authenticates; only the trusted keyring does. |
| gpg status lines in `verify` | Read from gpg's stdout (`--status-fd 1`) and split only at `\n`, which gpg escapes in a value. Its log on stderr quotes the user ID an unverified signature names, and python-gnupg ends a line there at more bytes than gpg escapes, so a signature could forge a `GOODSIG`. |
| gpg version | `--no-auto-key-import` needs the GnuPG minimum → [SETUP.md](SETUP.md#prerequisites-and-install); an older gpg rejects it when `GnuPG` opens, before any verify or sign → `GPGVerifyException` (Read). |
| Keyring cannot be loaded | → `GPGVerifyException` (Read). |
| The `gpg` binary cannot be run | python-gnupg raises `OSError` → `GPGVerifyException` (Read). |
| Several signatures | Valid when at least one is a good signature from the trusted keyring and none is bad; one by a key outside the keyring, by an expired or revoked key, or an expired signature neither verifies nor cancels a good one. gpg may stop at a signature whose key is missing before it checks the next one. |
| `verify`, gpg reports unreadable or unexpected signature input (`NODATA`, `UNEXPECTED`, `ERROR`) | → `GPGVerifyException` (Read), even beside a good signature. |
| `verify`, text gpg may verify only in part: a line over `MAX_SIGNED_LINE` (19 993 bytes, a CR included), a NUL, or a CR that does not end a line | → `GPGVerifyException` (Read), before gpg runs. Under a text signature gpg ignores the rest of such a line and the NUL and CR bytes at its end, so unsigned text would read as signed. |
| `verify`, scope of the partly verified text check | The whole `Release` or `InRelease` as served, dash-escaping and armor included, whatever the signature type, though a binary signature covers every byte. |
| gpg's closing `FAILURE` status | Does not refuse: gpg also reports it for a signature by a key outside the keyring. |
| `verify`, invalid signature or malformed signed message | → `GPGVerifyException` (Read). |
| Non-blank text after `-----END PGP SIGNATURE-----`, an unescaped `-` body line, or a message header that is not `Name: value` with a letters-only name and a non-empty value | → `GPGVerifyException` (Read). |
| `verify(data)`, signature armor in any other format than the Signature armor row, as with a junk line gpg would skip | → `GPGVerifyException` (Read). |

## Checksums

Digest helpers and the algorithm-name lists are txstore's →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#digests); the Debian
hash-block layer over them is `repo/hashes.py`.

| Item | Rule |
| -- | -- |
| Algorithms | `MD5Sum`, `SHA1`, `SHA256`, `SHA512`; `MD5Sum` exists for Debian compatibility and new behavior never relies on it alone. |
| `SHA1` | A `SHA1`-only record verifies: debkit filters nothing from txstore's comparison list; how algorithms combine → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#digests); requiring `SHA256` or `SHA512` → [ROADMAP.md](ROADMAP.md#features). |
| `ChecksumOpen`, `calc_digests`, `compare_digests`, `normalize_digests` | txstore; comparison semantics, including that MD5 alone never makes a match → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#digests). |
| Non-overlapping, unknown, or mismatched digests | `verify_checksum` returns `False`; what each path raises or logs → [Verification failures](#verification-failures). |
| Hash blocks | `parse_hash_block()` in `repo/hashes.py` splits a `Release` hash field, a `Checksums-<algorithm>` field, or a `Sources` `Files` field into `(digest, size, filename)` triples; a trailing partial run is dropped. |
| Hash block names | A written `Release` hash block takes the spelling in the Algorithms row; names compared → [VALIDATION.md](VALIDATION.md#field-names). |
| Index skip during sync | The target `Release` digest block is compared before the stored object metadata; which entries that settles → [VALIDATION.md](VALIDATION.md#index-selection). |

## Verification order

`Repo.verify_checksum(filename, digests)` returns `True` at the first source that verifies:

1. `Release`, `InRelease`, and `Release.gpg` are answered by the digests of the bytes the root
   Release load fetched, and by nothing else: neither a digest block nor a stanza that names one can
   vouch for it, and a file the load did not fetch fails; a copied file outside the layout that
   shares one of their Release keys, as `Release` at the storage root does under a dist, and holds
   other bytes → `ChecksumException` (Distrustful). No stanza can plan that copy →
   [VALIDATION.md](VALIDATION.md#filename-safety).
2. A matching entry in any component package index, whatever the path's suffix, but only for a path
   the root `Release` does not list: each container keys by the `Filename` field it parsed, so a
   path no index names misses and falls through.
3. For an index the root `Release` lists, any `Release` digest block that lists it, root or
   per-component: a disjunction over one iterator, so which block answers is not observable. For a
   package it lists, which is no index, the root block alone.

A `sync` writes a root Release file from the bytes its signature and freshness checks read, never
from a second fetch, so other bytes the source serves after the load do not reach the target.

The signed root `Release` owns every key in its digest block, so step 2 is skipped for such a key
and the digest decides. A package index is remote metadata, and a stanza naming a listed index would
otherwise define that path's content in place of the GPG-rooted digest. A key only a per-component
`Release` lists is no index → [VALIDATION.md](VALIDATION.md#index-selection), so step 2 answers for
it, as apt checks a package against its stanza alone.

Steps 1 and 3 look the path up under its Release key, `RepoParams.release_key()`, whatever its
suffix: a Release-listed `.tar.gz` such as a dep11 icon tarball is an index, not a package →
[VALIDATION.md](VALIDATION.md#repository-index-paths). They answer also for a package the root
`Release` lists, which is no index → [VALIDATION.md](VALIDATION.md#filename-safety). Which path a
listed key names, and which is a payload spelled like it →
[VALIDATION.md](VALIDATION.md#index-selection); step 2 answers for that payload.

Otherwise it returns `False`; callers differ → [Verification failures](#verification-failures).

## Release freshness

Implemented by `RootRelease.check_fresh_against()` in `repo/release.py`; `sync` runs it before each
pass builds its transfer lists, when GPG verification is on and `--allow-release-rollback` is not
set. A signature proves who signed a Release, not that it is current, and a sync from an older one
can delete newer packages → [VALIDATION.md](VALIDATION.md#index-selection).

| Condition | Result |
| -- | -- |
| Source `Valid-Until` earlier than now | → `ReleaseFreshnessException` (Distrustful) |
| Source `Date` earlier than the loaded target `Date` | → `ReleaseFreshnessException` (Distrustful) |
| Source `Date` missing while the loaded target has a `Date` | → `ReleaseFreshnessException` (Distrustful) |
| Source `Date` or `Valid-Until` malformed → [VALIDATION.md](VALIDATION.md#release-dates) | → `ReleaseFreshnessException` (Distrustful) |
| Target trust | The operator owns the target, so its Release sets the floor unverified: whoever can write the target can roll it back directly, and `--allow-release-rollback` recovers from a bad floor. |
| Target compared | The target as read under txstore's `history_lock` → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#locking), so a peer commit that lands before the lock is granted is the floor; `--verify-existing` checks that same read |
| Target reset as corrupt | Its indices are ignored → [Verification failures](#verification-failures), but the `Date` its Release carried before the reset stays the floor |
| Later pass | The source is compared with the staged target and with the target as the run found it, so a staged target cannot lower the floor |
| Target loaded from `InRelease` | Its `Date` is read from the signed body → [GPG](#gpg), even though the target is not verified |
| Source `Valid-Until` missing, target not loaded, or target without `Date` | Not compared |
| Target `Date` malformed | Logged, not compared |
| `--allow-release-rollback` → [CONFIG.md](CONFIG.md#sync) | Checks skipped; a warning is logged once per run |
| Redirects where freshness goes unchecked | Allowed. On every command but `sync`, and on `sync` wherever the rows above skip the comparison, any host a redirect reaches, such as a `--redirect-targets` CDN, can serve an older or expired Release that still carries a valid signature. |

## Verification failures

| Path | Failure |
| -- | -- |
| `sync` transfer digest mismatch | Target object deleted, then `ChecksumException` (Distrustful); the surrounding transaction discards every staged footmark → [STORAGE.md](STORAGE.md#transactions). |
| `sync` transfer digest mismatch, absent entry | Target object deleted, then skipped with a warning → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync` transfer past its recorded `Size`, absent entry | No target object left; skipped with a warning → [VALIDATION.md](VALIDATION.md#index-selection). |
| `check` payload digest mismatch | Logged and counted as an error; `--fix` deletes the object and counts it fixed unless another dist sharing the root may record its bytes → [VALIDATION.md](VALIDATION.md#index-selection). An unfixed error fails the check → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| `sync` held payload of another size | Logged and copied again without `--verify-existing` → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync --verify-existing` payload digest mismatch | Without `--indices-only`, logged and, under the same shared-root rule, deleted, so the sync copies it again; transaction → [STORAGE.md](STORAGE.md#transactions). |
| `sync --verify-existing` kept payload | A corrupt payload the shared-root rule keeps is logged as not deleted; overwriting it follows the shared-root replace rule → [VALIDATION.md](VALIDATION.md#index-selection). |
| `sync --verify-existing --indices-only` payload digest mismatch | Each is logged, and a final warning counts the failures not deleted: the run copies no payload, so it deletes none. |
| `insert` `.changes` file | A `.changes` file whose SHA256 differs from `--changes-sha256` → `ChecksumException` (Distrustful). |
| `insert --changes-filename` payload | Each transferred `.deb` is compared with its `Checksums-Sha256` entry unless digest verification is off, before the pool object rule → [VALIDATION.md](VALIDATION.md#filename-safety); a mismatch → `ChecksumException` (Distrustful). |
| `insert --changes-filename` payload mismatch | The transaction discards the staged transfer → [STORAGE.md](STORAGE.md#transactions). |
| `insert --deb-filename` payload | No manifest lists it, so it is never verified. |
| `insert` signed `.changes` | Parsed from its `cleartext_body`; its signature is not verified, so `--changes-sha256` is the only check on the file. |
| `insert` trust in the incoming storage | Trusted like `--deb-filename` input: whoever can write it can publish, since an unpinned `.changes` only shows the upload is consistent with itself. Pin `--changes-sha256` from a channel the uploader cannot write; uploader signatures → [ROADMAP.md](ROADMAP.md#features). |
| `insert` `.changes`, malformed signed message | → `ChangesException` (Read). |
| Corrupted target indices during `sync` | Logged, target reset, sync proceeds and copies every selected index again → [VALIDATION.md](VALIDATION.md#index-selection); a reset target lists no package for `--verify-existing` to check. |
| GPG verification | Refusals → [GPG](#gpg). |

## Implementation rules

- Stream payloads; never load a package only to digest it → [STYLE.md](STYLE.md#performance).
- A verification failure stops the operation with a typed exception; never degrade to a warning
  outside the cases in [Verification failures](#verification-failures).
- Use txstore's digest helpers for normalization and comparison and `repo/hashes.py` for hash-block
  parsing; callers do not reimplement them.

## Maintenance

Change verify, sign, or hash-block semantics here and in `repo/gnupg.py` or `repo/hashes.py`
together, with success and failure tests per [TESTING.md](TESTING.md#required-coverage). Digest
semantics change in txstore.
