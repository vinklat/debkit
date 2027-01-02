# Quick how-to

Worked examples for the `debkit` CLI: inspecting, changing, mirroring, checking, and reverting
Debian repositories. Most flags shown have a `DEBKIT_*` environment variable, listed in
[CONFIG.md](../../CONFIG.md); `--verify-existing`, `--indices-only`, `--fix`, `--dry-run`, and
`--orphans` are flags only.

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
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust). An empty
value or an unknown AWS profile stops the run →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#construction).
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

Every package matching all regex patterns is removed from each component the target URL names, in
every binary architecture the target's `Release` names, and in its `binary-all` index where apt
reads it; in a flat repository, whose URL names no component, it is removed from the one package
index. Other indices are not changed. In a repository with components, a file one of them still
lists is kept, and one that cannot be read can stop the removal before anything is deleted →
[VALIDATION.md](../../VALIDATION.md#index-selection). A mirrored `Sources` index is read-only, so a
matching source package is kept and logged → [VALIDATION.md](../../VALIDATION.md#sources-stanzas).
Pattern rules → [VALIDATION.md](../../VALIDATION.md#package-pattern-matching).

## Mirror a repository

### Into a local directory

Mirrors a public repository into `debian` under the current working directory. The source `Release`
is verified against the trusted keyring, as for [List packages](#list-packages); when it does not
verify → [below](#when-a-signature-does-not-verify).

The user running debkit must be able to read every directory under the target. On a mounted disk,
use a subdirectory such as `/srv/mirror/debian`, not the mount point, whose `lost+found` only root
can read →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#failure-semantics):

```bash
export DEBKIT_SOURCE_URL="https://deb.debian.org/debian bookworm main contrib non-free"
export DEBKIT_TARGET_URL="debian bookworm main contrib non-free"

debkit sync
```

In a repository with components, a sync mirrors the indices the source `Release` lists for the
selected components and architectures, as `Packages`, `Contents`, `Translation` files, dep11
metadata, and `Commands`, but never the `debian-installer` ones →
[VALIDATION.md](../../VALIDATION.md#index-selection). Trim the set with exclude globs when the
mirror does not need all of it:

```bash
debkit sync --indices-exclude '*/i18n/*,*/dep11/icons-*'
```

Some files are skipped with a warning. From a flat repository, whose URL names no component, a sync
mirrors only the listed files named like an index and not in a subdirectory, so not `md5sum.txt` or
`dep11/`. From any repository, it skips a package whose file name does not end like a Debian one, as
`.ipk`, though the mirrored index still lists it →
[VALIDATION.md](../../VALIDATION.md#filename-safety). It also skips an index, as a `Contents` or
`Translation` file, that the source lists but serves with the wrong content, or that an `http://` or
`https://` source refuses (HTTP 403 or 410). With `--skip-verify`, wrong content is not noticed and
is copied.

An index the source lists but does not have (HTTP 404) is skipped without a warning. The sync still
fails on any other error, as HTTP 503 or a refusal by an `s3://` source. It also fails when the
broken or missing file is an index the mirror holds an older copy of, when a `Packages` or `Sources`
index it loads is broken, or is missing in every form, or when the `Release` beside it is broken →
[VALIDATION.md](../../VALIDATION.md#index-selection).

Run it again later first. If a `Contents` or `Translation` file still fails, exclude it by its full
file name, as `--indices-exclude '*Contents-amd64'`, and keep that glob in later syncs and checks;
the mirror then goes without the file. For a `Packages` or `Sources` index, a glob does not always
help, since debkit reads the index from the source even when it is excluded →
[VALIDATION.md](../../VALIDATION.md#index-loading). Never exclude every form of a `Packages` index:
apt cannot use such a mirror, and `check --fix` deletes the packages only that index lists, in the
places named in [Check and fix](#check-and-fix) →
[VALIDATION.md](../../VALIDATION.md#index-exclude-globs).

A later `sync` tries a skipped index again only when it has something else to sync →
[VALIDATION.md](../../VALIDATION.md#index-selection). If the fault was temporary, run your usual
`debkit sync` first, so the packages are up to date, then run it again with `--indices-only` added.
If the source changed between the two runs, the mirror can keep old package files →
[Verify existing packages while syncing](#verify-existing-packages-while-syncing). Keep the same
`--architectures` and `--indices-exclude` both times: without them the defaults apply, and the sync
can copy or delete other files → [CONFIG.md](../../CONFIG.md#sync).

Every compression the source publishes is mirrored too, uncompressed forms included →
[VALIDATION.md](../../VALIDATION.md#index-selection). A glob that names the bare file drops only
that form, since matching runs on the whole path:

```bash
debkit sync --indices-exclude '*/Contents-all,*/Contents-amd64,*/Contents-arm64'
```

A sync does not copy an excluded index. It keeps a copy the target already holds until the source
changes that index, and then deletes it, since the new `Release` no longer matches the old copy →
[VALIDATION.md](../../VALIDATION.md#index-selection). To delete it sooner, run `check --fix` with
the same selection as the sync → [Check and fix](#check-and-fix).

Several dists can share one target root, as in the Debian archive: sync each into the same URL with
its own dist; a sync whose source and target name different dists fails. So does one whose target
URL leaves out the components while the source URL names them: without components, a URL means a
flat repository → [VALIDATION.md](../../VALIDATION.md#debian-source-strings). A sync keeps every
other dist's `dists/<dist>/` tree and the `pool/` files that dist lists →
[VALIDATION.md](../../VALIDATION.md#index-selection). Name the same components in both URLs: a sync
also deletes a component that only the target URL names, with its packages and its package indices,
excluded or not.

A sync of a flat repository does not read what the dists beside it list, so it can overwrite or
delete a package file they share → [ROADMAP.md](../../ROADMAP.md#known-deviations). Give a flat
repository its own target root.

Some repositories keep their binary packages under their own `dists/<dist>/` instead of `pool/`; a
sync mirrors them there, but skips a `.deb` that the `Release` lists and no package index does. For
a `.deb` the `Release` lists, debkit can warn that it `is no index`, whether the sync mirrors it or
skips it, so that warning alone does not mean a package is missing →
[VALIDATION.md](../../VALIDATION.md#filename-safety).

A dist nested in another's tree, as `dists/bookworm/mongodb-org/8.0/` in `dists/bookworm/`, is not
protected like a dist beside it. A sync of the outer dist writes the packages its index places under
the nested tree over the nested dist's copies. A sync or `remove` of any dist of the root deletes a
package it drops even if the nested dist still lists it, and a sync of either deletes an index file
the other still lists, when it drops that file, or does not select it and its source lists another
version than the one held. A `check --fix` can delete the nested dist itself →
[Check and fix](#check-and-fix), [ROADMAP.md](../../ROADMAP.md#known-deviations). Sync such dists
into separate target roots.

Source packages are mirrored only when you select the `source` architecture, which brings both the
`Sources` indices and every `.dsc`, `.orig.tar.*`, and `.debian.tar.*` payload they name:

```bash
debkit sync --architectures amd64,arm64,source
```

Select `all` only for a repository that declares no other binary architecture. Elsewhere, where apt
reads a separate `binary-all` index, as in packages.microsoft.com, a sync copies the packages it
lists too → [VALIDATION.md](../../VALIDATION.md#architectures). Do not exclude that index with
`--indices-exclude`: apt looks for it in your mirror too, and without it there `check --fix` deletes
the packages only it lists, in the places named in [Check and fix](#check-and-fix) →
[VALIDATION.md](../../VALIDATION.md#index-exclude-globs).

Without `source` the source indices are skipped, like any unselected architecture. Selecting
`source` against a repository that publishes none fails the run, as an unavailable architecture does
→ [VALIDATION.md](../../VALIDATION.md#index-loading). A sync with `source` selected also fails when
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
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust); the full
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
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#http-redirects).
From an `http://` repository the first hop is followed only to the same URL over `https`, so a
server that redirects plain `http` straight to a CDN is refused; use the repository's `https://` URL
then. Keep each target as narrow as possible: the repository's server chooses any path under it.

Why the checks are strict: a redirect lets whoever controls the repository's server send debkit to
another host. Unchecked, it could name an internal IP address, hand the repository's credentials to
that host, or fall back to plain `http`; txstore prevents each of these →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#http-redirects).
A CDN is a third party, so its files are trusted only because the `Release` signature and the
digests check them against the trusted keyring. That is why `--allow-redirects` refuses every
`--skip-verify*` switch → [CRYPTO.md](../../CRYPTO.md#verification-switches), and why only
GPG-verified repositories follow redirects, never the `sync` target, whose `Release` is read
unverified, nor `--incoming-url` → [STORAGE.md](../../STORAGE.md#construction). For `sync`, once the
target holds a dated `Release`, the freshness check keeps a replayed older one out, which
`--allow-release-rollback` gives up; other commands do not check `Release` freshness →
[CRYPTO.md](../../CRYPTO.md#release-freshness). Allow only hosts whose DNS you trust: txstore never
checks what a name resolves to, so an allowed host pointing inside your network is followed; more →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#redirect-residual-risks).

### When a signature does not verify

A repository signs its `Release` in one or both of two ways: `Release.gpg` is a separate signature
of the `Release` file, and `InRelease` is a copy of the `Release` with the signature inside. Unless
you turn GPG verification off, debkit checks every one it finds, and each must be good. An
`InRelease` must also say the same as a `Release` beside it → [CRYPTO.md](../../CRYPTO.md#gpg):

| Signatures | `InRelease` content | Result |
| -- | -- | -- |
| all good | same as `Release`, or only one of `Release` and `InRelease` exists | read |
| all good | differs from `Release` | stops: `Distrustful object.` |
| one that does not verify, or an `InRelease` malformed, as with text after the signature | any | stops: `Can't read repository.` |
| none | — | stops: `Can't read repository.` |

A signature file that an `http://` or `https://` source answers with HTTP 403 or 410 counts as
missing, with a warning, since some servers answer that way for a file they do not have. If no
signature is left, debkit stops with `Can't read repository.` and shows the status. With
`--skip-verify-gpg` it reads the repository as unsigned instead, and a `sync` then deletes the
signature files the mirror holds → [CRYPTO.md](../../CRYPTO.md#gpg).

Every command that reads a repository follows these rules, except for the target of a `sync`, which
is read unverified. A `sync` that stops leaves the target unchanged.

**`Can't read repository.`** with `GPG not valid signature!` most often means that the signing key
is missing from the trusted keyring or has expired. Import the repository's current key, the way the
[quick start](../../README.md#quick-start) does. gpg's own reason is logged at debug level, where
`ERRSIG` usually means a missing key, `EXPKEYSIG` an expired one, and `BADSIG` a changed file:

```bash
debkit --log-level DEBUG sync
```

`NODATA`, or a `Broken pipe` error in place of a reason, means that gpg could not read the
signature, as when `Release.gpg` is cut short or is an HTML page. Importing a key does not help
there, nor with `BADSIG`: try again later, and if it stays, tell the repository's owner. Do not turn
GPG verification off to get past it.

**`Can't read repository.`** with a message about the `Signed file`, `Signed message`, or
`Signature armor` means that the signed file itself is at fault, so importing a key does not help.
Either the source made the file wrong, or someone changed it on the server or on the way to you. Try
again later; if it stays, tell the repository's owner. Do not turn GPG verification off to get past
it.

If `Can't read repository.` comes with `a line longer than gpg verifies` and the repository is your
own, an `insert` or `remove` by an older debkit may have saved it that way, as with hundreds of
components. Undo that change with `revert` in the storage that holds the broken file: after a failed
`sync` that is the source, not your mirror. Name that storage with `--target-url`. `revert` undoes
the last change there, so any later one, also to another dist, goes first and has to be made again.
`log` and `revert --dry-run` show only when each change was made, so after each `revert` run
`debkit list` on the broken dist, and stop once it works →
[Transaction history](#transaction-history).

**`Can't write repository.`** with `a line longer than gpg verifies` means that debkit refused such
a change before saving it. The repository is as it was, so do not revert anything: use fewer or
shorter component names, or put the packages in another dist.

When the message starts with `Changes: malformed signed file:`, the fault is in the `.changes` file
you passed to `insert`, not in the repository: sign or copy the upload again. If you set
`DEBKIT_CHANGES_SHA256`, set it to the digest of the new file, taken where the file was signed, not
from the incoming storage.

**`Distrustful object.`** with `Release and InRelease carry different content.` means that the two
files are out of step, as when the source is being updated. Try again later; if it stays, tell the
repository's owner, since one of the files may have been changed after signing.

## Check consistency

### Verify existing packages while syncing

Checks every existing target package before syncing and fixes corrupted files →
[CRYPTO.md](../../CRYPTO.md#verification-failures). This reads every package, so it is far more data
intensive than a plain sync. With `--indices-only` it reports corrupted files and leaves them in
place.

A plain `sync` already replaces a package whose size differs from the one the source records, with a
warning, unless you pass `--skip-verify`; when it keeps the package or fails instead →
[VALIDATION.md](../../VALIDATION.md#index-selection). If it fails because a package the mirror holds
is larger than its recorded size, the source records a wrong size. apt refuses that package from the
source too, so tell the repository's owner. Until the record is corrected, one
`sync --verify-existing` lets later syncs pass only if the mirror already holds the source's file
and its indices list it; with an older file or older indices, it keeps failing.

A plain `sync` can miss other content of the same size. So after a `sync --indices-only`, which
leaves old copies of packages the source changed under the same file name, run
`sync --verify-existing` once in place of the next plain `sync`: apt refuses the old copies →
[VALIDATION.md](../../VALIDATION.md#index-selection).

```bash
debkit sync --verify-existing
```

### Standalone check

Loads the indices, detects missing packages, downloads every package and validates its checksums.
Exit status is 0 when the repository is consistent, otherwise 1 →
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); `-o json` gives a machine-readable report.
Name the components and architectures as for [Check and fix](#check-and-fix): whatever they leave
out in the places listed there is reported as an orphan, and the check exits 1.

```bash
debkit check
```

### Check and fix

Deletes two kinds of files. A package the repository lists is deleted wherever it is when its
checksum is wrong, even if another repository in the storage root needs it; only a check of a
repository with components keeps one that another dist directly under `dists/` may need →
[VALIDATION.md](../../VALIDATION.md#index-selection). An orphan, a file the repository does not
list, is deleted only in the places below, a file you put there yourself included; anywhere else in
the storage root it is neither reported nor deleted →
[VALIDATION.md](../../VALIDATION.md#purge-scope):

| Target URL | Cleaned of orphans |
| -- | -- |
| With components, as `… bookworm main` | `dists/bookworm/` and `pool/` |
| Flat in a directory, as `… stable` | `stable/` |
| Flat at the storage root, as `… /`, or any name that is not only letters and digits, as `… stable/` or `… jammy-updates` → [VALIDATION.md](../../VALIDATION.md#distribution-names) | No directory; directly in the storage root, binary packages and files named like an index, as `Packages.gz`, `Contents-amd64.gz`, or an uncompressed `icons-64x64.tar`, but no compressed tarball → [VALIDATION.md](../../VALIDATION.md#filename-safety) |

Do not run it when one of these places also holds something else:

- A flat repository with packages in `pool/`, where `insert` puts them, beside one with components.
  Checking the one with components deletes the flat one's packages there.
- Another repository or other files in `pool/` or in the directory of a flat repository.
- For a flat repository at the storage root, a binary package or a file named like an index directly
  in the root that belongs to something else, as a `.deb` you put there yourself.
- A dist nested in another's tree, as `dists/bookworm/updates/` in `dists/bookworm/`. Checking the
  outer dist deletes the nested one, and checking any other dist can delete packages that only the
  nested one lists → [ROADMAP.md](../../ROADMAP.md#known-deviations).

Other dists directly under `dists/`, and the packages they list, are kept when the checked
repository has components → [VALIDATION.md](../../VALIDATION.md#index-selection). Being listed in
the `Release` does not protect every file in a cleaned directory: a `.deb` that no package index
lists is deleted, and in the directory of a flat repository so is any other file that is neither an
index nor a listed package, as an `archive.key` →
[VALIDATION.md](../../VALIDATION.md#filename-safety).

Delete by hand an old package anywhere else, as one in the `pool/` of a flat repository or in
`debs/`, and an old source package file or compressed `icons-*` tarball directly in the storage
root: no check reports them → [VALIDATION.md](../../VALIDATION.md#purge-scope).

After you stop mirroring a component, an architecture, or an index, a `sync` leaves its packages in
place, and its index files until the source changes them, so run this then. An `all` package is
often listed both by an index you still mirror and by one you stopped mirroring. When the source
drops it from the first, a `sync` keeps it only if the old index is still in place, can be read, and
is listed unchanged in the source's `Release`; otherwise that `sync` deletes the package →
[VALIDATION.md](../../VALIDATION.md#index-selection). Run it also after a `sync --indices-only`,
once a full `sync --verify-existing` has followed: no later `sync` deletes the packages the source
dropped in between → [VALIDATION.md](../../VALIDATION.md#index-selection). Run it too after a `sync`
that repaired a damaged mirror, one whose `Release` was missing or whose package index was missing,
unreadable, or failed its checksum: that `sync` can leave files the source dropped →
[VALIDATION.md](../../VALIDATION.md#index-selection). Beside another dist that lacks an index its
`Release` lists, as a mirror of fewer architectures, neither a sync nor a check deletes leftover
`pool/` packages, and a check does not report them; a warning names that dist →
[VALIDATION.md](../../VALIDATION.md#index-selection). The signed root `Release` decides what is an
index, so a per-arch `Release` it does not list is an orphan too →
[VALIDATION.md](../../VALIDATION.md#index-loading). So is an index file in a form `insert` or
`remove` does not write, such as `Packages.zst`, once one of them changed that index →
[VALIDATION.md](../../VALIDATION.md#repository-index-paths). A check selects indices and packages
the way a sync does, so name every component of the repository in the target URL and every
architecture in `--architectures`, those only an `insert` used included, and pass the same
`--indices-exclude` the mirror was synced with: anything outside them in the places above counts as
an orphan and is deleted → [CONFIG.md](../../CONFIG.md#check). The deletions are recorded, so
`revert` can undo them → [Transaction history](#transaction-history). A fix that leaves errors
behind still commits its deletions and exits 1 → [STORAGE.md](../../STORAGE.md#transaction-outcome).
A mirror synced with `source` needs:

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
changes. Use `--history-max-age=0` to switch pruning off →
[CONFIG.md](../../CONFIG.md#global-flags). The full rule →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#retention).

`--orphans` additionally removes hidden footmark objects that belong to no recorded transaction, the
residue of an interrupted write. After a write that failed with
`The commit or its history record failed`, check the repository first: that residue can hold the
only copy of a file →
[txstore transactions guide](https://github.com/vinklat/txstore/blob/v0.1.9/docs/guides/transactions.md#save-what-exists-only-once).

## Further reading

- [CONFIG.md](../../CONFIG.md) for every flag, environment variable, and default.
- [VALIDATION.md](../../VALIDATION.md) for source strings, URL schemes, pattern rules, and
  `--redirect-targets` entries.
- [STORAGE.md](../../STORAGE.md) for backends, transactions, history, and which repositories follow
  redirects.
- [CRYPTO.md](../../CRYPTO.md) for GPG verification, signing, and checksum policy.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) for the exit messages you will see.
- [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.9/CONFIG.md#tls-trust) for S3 and
  HTTP CA trust.
- [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#http-redirects)
  for which redirects are followed, and its
  [residual risks](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#redirect-residual-risks).
