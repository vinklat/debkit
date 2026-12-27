# Quick how-to

Worked examples for the `debkit` CLI: inspecting, changing, mirroring, checking, and reverting
Debian repositories. Most flags shown have a `DEBKIT_*` environment variable, listed in
[CONFIG.md](../../CONFIG.md); `--verify-existing`, `--fix`, `--dry-run`, and `--orphans` are flags
only.

## Describe a repository

Repositories are addressed the way an APT source line does it:
`https://deb.debian.org/debian bookworm main contrib non-free` names the server, the distribution,
and the components. Wherever the tool asks for a repository, pass this string. The URL scheme picks
the storage backend:

- a filesystem path, or `fs://` with an absolute path, for a local directory,
- `s3://` for an S3-compatible bucket,
- `https://` or `http://` for a served repository, read only.

Details → [VALIDATION.md](../../VALIDATION.md#debian-source-strings) and
[VALIDATION.md](../../VALIDATION.md#storage-urls).

## Inspect a repository

### List packages

From a public HTTP repository. Its `Release` is verified against the trusted keyring, so import the
Debian archive keys first, as in the [quick start](../../README.md#quick-start):

```bash
debkit --target-url="https://deb.debian.org/debian bookworm main contrib non-free" list
```

From a local directory (`debian`, resolved against the current working directory; any absolute or
relative path works, `..` included). The dist and components follow the path as for any source:

```bash
debkit --target-url="debian bookworm main contrib non-free" list
```

From an S3 bucket; the secret key is read only from its variable, never from a flag →
[CONFIG.md](../../CONFIG.md#secrets):

```bash
export DEBKIT_TARGET_URL="s3://s3.example.com/bucket/prefix bookworm main"
export DEBKIT_S3_ACCESS="XXX"
export DEBKIT_S3_SECRET="YYY"

debkit list
```

If the endpoint's certificate is signed by a private CA, keep TLS verification on and name the CA in
`AWS_CA_BUNDLE` or the AWS profile's `ca_bundle` →
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.7/CONFIG.md#tls-trust). An empty
value or an unknown AWS profile stops the run →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.7/STORAGE.md#construction).
`DEBKIT_SKIP_VERIFY_SSL=1` turns TLS verification off for every URL of the run, source and target
alike, and is a last resort → [CRYPTO.md](../../CRYPTO.md#verification-switches).

Add `-o json` to any inspecting command for machine-readable output:

```bash
debkit list -o json
```

### Repository statistics

```bash
debkit stats
```

```
Packages:
  main:
    amd64: 22.4 GB, 4083 packages
    arm64: 2.9 GB, 1503 packages
Indices read:
  1.0 MB, 5 files
```

```bash
debkit stats -o json
```

```json
{
  "packages": {
    "main": {
      "amd64": {
        "packages_total": 4083,
        "packages_bytes": 22414439636
      },
      "arm64": {
        "packages_total": 1503,
        "packages_bytes": 2889875804
      }
    }
  },
  "indices": {
    "files_total": 5,
    "files_bytes": 1038860
  }
}
```

### Dump the repository structure

Human-readable structure without the package list:

```bash
debkit dump
```

Everything the tool knows, for machine processing or backup (can be large):

```bash
debkit dump -o json > debian.json
```

## Change packages

### Add packages from a `.changes` upload

Place the `.changes` file and its `.deb` files in the incoming storage; the tool copies them into
the repository and rewrites the indices in one transaction, leaving the uploads in place.

```bash
export DEBKIT_TARGET_URL="s3://s3.example.com/repo bookworm main"
export DEBKIT_S3_ACCESS="XXX"
export DEBKIT_S3_SECRET="YYY"
export DEBKIT_GNUPG_PASSPHRASE="ZZZ"
export DEBKIT_GNUPG_HOME=/path/to/.gnupg
export DEBKIT_INCOMING_URL="s3://s3.example.com/incoming"
export DEBKIT_CHANGES_FILENAME=nginx.changes
export DEBKIT_CHANGES_SHA256="12345..."
export DEBKIT_COMPONENT=main

debkit insert
```

`DEBKIT_INCOMING_URL` may point at another bucket or prefix than the repository. Every variable
except the secrets `DEBKIT_S3_SECRET` and `DEBKIT_GNUPG_PASSPHRASE` is also a flag; see
`debkit insert -h`, [CONFIG.md](../../CONFIG.md#insert), and
[CONFIG.md](../../CONFIG.md#variable-only-settings).

### Add a single `.deb` file

```bash
export DEBKIT_TARGET_URL="s3://s3.example.com/repo bookworm main"
export DEBKIT_S3_ACCESS="XXX"
export DEBKIT_S3_SECRET="YYY"
export DEBKIT_GNUPG_PASSPHRASE="ZZZ"
export DEBKIT_GNUPG_HOME=/path/to/.gnupg
export DEBKIT_INCOMING_URL="s3://s3.example.com/incoming"
export DEBKIT_DEB_FILENAME=ansible-core_2.16.5-1ppa~jammy_all.deb
export DEBKIT_COMPONENT=main

debkit insert
```

### Remove packages

```bash
export DEBKIT_TARGET_URL="s3://s3.example.com/repo bookworm main"
export DEBKIT_S3_ACCESS="XXX"
export DEBKIT_S3_SECRET="YYY"
export DEBKIT_GNUPG_PASSPHRASE="ZZZ"
export DEBKIT_GNUPG_HOME=/path/to/.gnupg
export DEBKIT_PKG_PATTERN='{"Filename":"some_package1.deb|some_package2.deb"}'

debkit remove
```

Every package matching all regex patterns is removed from every component and binary architecture. A
mirrored `Sources` index is read-only, so a matching source package is kept and logged →
[VALIDATION.md](../../VALIDATION.md#sources-stanzas). Pattern rules →
[VALIDATION.md](../../VALIDATION.md#package-pattern-matching).

## Mirror a repository

### Into a local directory

Mirrors a public repository into `debian` under the current working directory. The source `Release`
is verified against the trusted keyring, as for [List packages](#list-packages); when it does not
verify → [below](#when-a-signature-does-not-verify):

```bash
export DEBKIT_SOURCE_URL="https://deb.debian.org/debian bookworm main contrib non-free"
export DEBKIT_TARGET_URL="debian bookworm main contrib non-free"

debkit sync
```

Every index the source `Release` lists is mirrored for the selected components and architectures:
`Packages`, `Contents`, `Translation` files, dep11 metadata, and `Commands`. Trim the set with
exclude globs when the mirror does not need all of it:

```bash
debkit sync --indices-exclude '*/i18n/*,*/dep11/icons-*'
```

Every compression the source publishes is mirrored too, uncompressed forms included →
[VALIDATION.md](../../VALIDATION.md#index-selection). A glob that names the bare file drops only
that form, since matching runs on the whole path:

```bash
debkit sync --indices-exclude '*/Contents-all,*/Contents-amd64,*/Contents-arm64'
```

An excluded index is also removed from the target →
[VALIDATION.md](../../VALIDATION.md#index-exclude-globs).

Several dists can share one target root, as in the Debian archive: sync each into the same URL with
its own dist. A sync removes only what its own dist drops, and keeps every other dist's
`dists/<dist>/` tree and the `pool/` files that dist lists →
[VALIDATION.md](../../VALIDATION.md#index-selection).

Some repositories keep their binary packages under their own `dists/<dist>/` instead of `pool/`; a
sync mirrors them there → [VALIDATION.md](../../VALIDATION.md#filename-safety).

A dist nested in another's tree, as `dists/bookworm/mongodb-org/8.0/` in `dists/bookworm/`, is not
kept: a sync of the outer dist writes the packages its index places under the nested tree over the
nested dist's copies, and a sync or `check --fix` of the outer dist deletes the nested Release,
indices, and the packages only the nested dist lists →
[ROADMAP.md](../../ROADMAP.md#known-deviations). Sync such dists into separate target roots.

Source packages are mirrored only when you select the `source` architecture, which brings both the
`Sources` indices and every `.dsc`, `.orig.tar.*`, and `.debian.tar.*` payload they name:

```bash
debkit sync --architectures amd64,arm64,source
```

Without it the source indices are skipped, like any unselected architecture. Selecting `source`
against a repository that publishes none fails the run, as an unavailable architecture does →
[VALIDATION.md](../../VALIDATION.md#index-loading). A sync with `source` selected also fails when
the repository keeps its source packages under its own `dists/<dist>/` →
[VALIDATION.md](../../VALIDATION.md#filename-safety). `insert` does not accept source packages →
[ROADMAP.md](../../ROADMAP.md#features).

### Into an S3 bucket

```bash
export DEBKIT_SOURCE_URL="https://deb.debian.org/debian bookworm main contrib non-free"
export DEBKIT_TARGET_URL="s3://s3.example.com/debian bookworm main contrib non-free"
export DEBKIT_S3_ACCESS="XXX"
export DEBKIT_S3_SECRET="YYY"
export DEBKIT_GNUPG_HOME=/path/to/.gnupg
# optional: DEBKIT_LOG_LEVEL=DEBUG, DEBKIT_LOG_FORMAT=json, DEBKIT_SKIP_VERIFY_GPG=1

debkit sync
```

Private-CA endpoints →
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.7/CONFIG.md#tls-trust); the full
note follows the S3 example under [List packages](#list-packages).

### From a repository that redirects

Some public repositories serve part of their files through a redirect, often to a CDN. Redirects are
refused by default, and a warning names the target (one log line, wrapped here); `sync` then stops
with an error, while `list`, `dump`, `stats`, and `check` may skip the architecture and go on, so
read the warnings → [VALIDATION.md](../../VALIDATION.md#index-loading):

```text
WARNING HTTP HEAD https://repo.example.com/debian/dists/bookworm/Release: redirect 302 to
https://cdn.example.net/debian/dists/bookworm/Release refused: redirects are not followed
```

Turn redirects on and allow a prefix of the logged target, such as the repository root on the CDN:

```bash
debkit --allow-redirects --redirect-targets https://cdn.example.net/debian sync
```

A redirect to the `https` form of the same URL, or to an `https` URL under the repository URL, needs
no target →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.7/VALIDATION.md#http-redirects).
From an `http://` repository the first hop is followed only to the same URL over `https`, so a
server that redirects plain `http` straight to a CDN is refused; use the repository's `https://` URL
then. Keep each target as narrow as possible: the repository's server chooses any path under it.

Why the checks are strict: a redirect lets whoever controls the repository's server send debkit to
another host. Unchecked, it could name an internal IP address, hand the repository's credentials to
that host, or fall back to plain `http`; txstore prevents each of these →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.7/VALIDATION.md#http-redirects).
A CDN is a third party, so its files are trusted only because the `Release` signature and the
digests check them against the trusted keyring. That is why `--allow-redirects` refuses every
`--skip-verify*` switch → [CRYPTO.md](../../CRYPTO.md#verification-switches), and why only
GPG-verified repositories follow redirects, never the `sync` target, whose `Release` is read
unverified, nor `--incoming-url` → [STORAGE.md](../../STORAGE.md#construction). For `sync`, once the
target holds a dated `Release`, the freshness check keeps a replayed older one out, which
`--allow-release-rollback` gives up; other commands do not check `Release` freshness →
[CRYPTO.md](../../CRYPTO.md#release-freshness). Allow only hosts whose DNS you trust: txstore never
checks what a name resolves to, so an allowed host pointing inside your network is followed; more →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.7/VALIDATION.md#redirect-residual-risks).

### When a signature does not verify

A repository signs its `Release` in one or both of two ways: `Release.gpg` is a separate signature
of the `Release` file, and `InRelease` is a copy of the `Release` with the signature inside. Unless
you turn GPG verification off, debkit checks every one it finds. When both are there, `Release.gpg`
has the last word on trust, and the two files must say the same → [CRYPTO.md](../../CRYPTO.md#gpg):

| `Release.gpg` | `InRelease` signature | `InRelease` content | Result |
| -- | -- | -- | -- |
| good | good | same as `Release` | read |
| good | refused | same as `Release` | read, with a warning |
| good | good or refused | differs from `Release` | stops: `Distrustful object.` |
| good | good or refused | malformed, as with text after the signature | stops: `Can't read repository.` |
| refused | any | any | stops: `Can't read repository.` |

With only one of the two, that signature must be good, and an `InRelease` must still say the same as
a `Release` beside it, or debkit stops with `Distrustful object.` With neither signature, debkit
stops with `Can't read repository.` Every command that reads a repository follows these rules,
except for the target of a `sync`, which is read unverified. A `sync` that stops leaves the target
unchanged.

**The warning.** gpg refused the `InRelease` signature, so debkit relies on `Release.gpg` and goes
on. Often gpg refuses a file layout that apt accepts, but the `InRelease` may also be signed with a
key that has expired or is missing from your trusted keyring; import a missing key first. The second
message is one log line, wrapped here:

```text
WARNING gpg returned a non-zero error code: 1
WARNING dists/bookworm/InRelease signature refused by gpg, and apt may refuse it too; its content
matches the Release verified by dists/bookworm/Release.gpg.
```

The packages are still verified, but the `InRelease` is copied as it is, so run `apt-get update`
against the mirror once to see whether apt accepts it. If apt refuses it, the source has to repair
it. A repaired signature alone does not make `sync` copy the file again →
[VALIDATION.md](../../VALIDATION.md#index-selection), so bring the packages up to date with the
first command and fetch the signature with the second. Keep this order and run them back to back:
`--indices-only` copies no packages, and a later `sync` does not notice one that the source replaced
under the same file name. Give every command the selection flags the mirror was synced with; without
`source`, for example, the first one deletes the mirrored source packages:

```bash
debkit sync
debkit sync --indices-only
```

If the source published in between, `debkit check` reports missing, outdated, or orphan files;
[`sync --verify-existing`](#verify-existing-packages-while-syncing) repairs all three.

**`Can't read repository.`** with `GPG not valid signature!` most often means that the signing key
is missing from the trusted keyring or has expired. Import the repository's current key, the way the
[quick start](../../README.md#quick-start) does. gpg's own reason is logged at debug level, where
`ERRSIG` usually means a missing key, `EXPKEYSIG` an expired one, and `BADSIG` a changed file. With
only an `InRelease`, `ERRSIG`, `BADSIG`, or `NODATA` can also mean a file layout that apt accepts
and gpg refuses, which no key fixes:

```bash
debkit --log-level DEBUG sync
```

**`Distrustful object.`** with `Release and InRelease carry different content.` means that the two
files are out of step, as when the source is being updated. Try again later; if it stays, tell the
repository's owner, since one of the files may have been changed after signing.

## Check consistency

### Verify existing packages while syncing

Checks every existing target package before syncing and fixes corrupted files →
[CRYPTO.md](../../CRYPTO.md#verification-failures). This reads every package, so it is far more data
intensive than a plain sync.

```bash
debkit sync --verify-existing
```

### Standalone check

Loads the indices, detects missing packages, downloads every package and validates its checksums.
Exit status is 0 when the repository is consistent, otherwise 1 →
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); `-o json` gives a machine-readable report.
Pass the selection flags the mirror was synced with, as for [Check and fix](#check-and-fix).

```bash
debkit check
```

### Check and fix

Deletes orphan files not referenced by any index and files with invalid checksums. The signed root
`Release` decides what is an index, so a per-arch `Release` it does not list is an orphan too →
[VALIDATION.md](../../VALIDATION.md#index-loading). A check selects indices and packages the way a
sync does, so pass it the same `--architectures` and `--indices-exclude` the mirror was synced with:
anything outside them counts as an orphan and is deleted → [CONFIG.md](../../CONFIG.md#check). The
deletions are recorded, so `revert` can undo them → [Transaction history](#transaction-history). A
fix that leaves errors behind still commits its deletions and exits 1 →
[STORAGE.md](../../STORAGE.md#transaction-outcome). A mirror synced with `source` needs:

```bash
debkit check --fix --architectures amd64,arm64,source
```

## Transaction history

Every `insert`, `remove`, `sync`, and `check --fix` that changed something is recorded, on `fs://`
and `s3://` targets, so the latest change can be undone. These commands address only the storage
root, so the URL needs no dist or components → [STORAGE.md](../../STORAGE.md#history-commands). A
write that fails inside its transaction ends with a warning saying whether it was rolled back or may
have left the target partially updated → [STORAGE.md](../../STORAGE.md#transaction-outcome).

```bash
debkit --target-url="debian" log
debkit --target-url="debian" log -o json
debkit --target-url="debian" revert --dry-run
debkit --target-url="debian" revert
```

`revert` undoes only the most recent recorded transaction and removes it from the history, so
repeated reverts walk back one change at a time. How history is stored and locked →
[STORAGE.md](../../STORAGE.md#history-commands).

### Pruning old transactions

The history is bounded: a record is dropped once it is older than `--history-max-age` days, unless
it is among the newest `--history-keep` transactions. Pruning happens automatically after each
recorded write, and on demand:

```bash
debkit --target-url="debian" prune --dry-run
debkit --target-url="debian" prune
debkit --target-url="debian" --history-max-age=30 --history-keep=5 prune
debkit --target-url="debian" prune --orphans --dry-run
```

A pruned transaction stays applied and stops being revertable; nothing in the repository itself
changes. `--orphans` additionally removes hidden footmark objects that belong to no recorded
transaction, which is how residue of an interrupted write is reclaimed. Use `--history-max-age=0` to
switch pruning off → [CONFIG.md](../../CONFIG.md#global-flags). The full rule →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.7/STORAGE.md#retention).

## Further reading

- [CONFIG.md](../../CONFIG.md) for every flag, environment variable, and default.
- [VALIDATION.md](../../VALIDATION.md) for source strings, URL schemes, pattern rules, and
  `--redirect-targets` entries.
- [STORAGE.md](../../STORAGE.md) for backends, transactions, history, and which repositories follow
  redirects.
- [CRYPTO.md](../../CRYPTO.md) for GPG verification, signing, and checksum policy.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) for the exit messages you will see.
- [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.7/CONFIG.md#tls-trust) for S3 and
  HTTP CA trust.
- [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.7/VALIDATION.md#http-redirects)
  for which redirects are followed, and its
  [residual risks](https://github.com/vinklat/txstore/blob/v0.1.7/VALIDATION.md#redirect-residual-risks).
