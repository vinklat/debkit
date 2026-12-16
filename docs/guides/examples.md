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
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.5/CONFIG.md#tls-trust). An empty
value or an unknown AWS profile stops the run →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.5/STORAGE.md#construction).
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
is verified against the trusted keyring, as for [List packages](#list-packages):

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
`dists/<dist>/` tree and the `pool/` files that dist lists. A dist nested in another's tree, as
`bookworm/mongodb-org/8.0`, is one too: a sync that would copy into its tree fails and copies
nothing, and so does a sync of the nested dist that would overwrite an index the dist around it
lists. A dist on the root that does not load, a `dists/<x>/` tree no Release names, or a `dists`
tree listed in another letter case such as `Dists/`, leaves the root unknown: the sync then deletes
nothing outside its own `dists/<dist>/` and no binary package inside it, and fails rather than
replace a held payload with different bytes. An index in its own tree that its Release does not
list, as one of a nested dist that lost its Release, leaves the root unknown and also freezes that
tree: nothing in it is deleted until you remove the index. Such an unlisted index in another dist's
tree leaves the root unknown in the same way → [VALIDATION.md](../../VALIDATION.md#index-selection).
A component you stop selecting is not frozen: a sync purges its indices and payloads as orphans,
counted toward the deletion limit below.

A sync fails, and leaves the target unchanged, if it would delete more than `--max-delete-percent`
of the target's files; the index files it still mirrors, files another dist on the same root uses or
an unknown root keeps, and refused index keys are not counted, but an index you exclude is. For an
intended large trim, raise the limit for that run (`100` turns it off) →
[CONFIG.md](../../CONFIG.md#sync), [VALIDATION.md](../../VALIDATION.md#index-selection).

Source packages are mirrored only when you select the `source` architecture, which brings both the
`Sources` indices and every `.dsc`, `.orig.tar.*`, and `.debian.tar.*` payload they name:

```bash
debkit sync --architectures amd64,arm64,source
```

Without it the source indices are skipped, like any unselected architecture. Selecting `source`
against a repository that publishes none fails the run, as an unavailable architecture does →
[VALIDATION.md](../../VALIDATION.md#index-loading). `insert` does not accept source packages →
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
[txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.5/CONFIG.md#tls-trust); the full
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
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#http-redirects).
From an `http://` repository the first hop is followed only to the same URL over `https`, so a
server that redirects plain `http` straight to a CDN is refused; use the repository's `https://` URL
then. Keep each target as narrow as possible: the repository's server chooses any path under it.

Why the checks are strict: a redirect lets whoever controls the repository's server send debkit to
another host. Unchecked, it could name an internal IP address, hand the repository's credentials to
that host, or fall back to plain `http`; txstore prevents each of these →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#http-redirects).
A CDN is a third party, so its files are trusted only because the `Release` signature and the
digests check them against the trusted keyring. That is why `--allow-redirects` refuses every
`--skip-verify*` switch → [CRYPTO.md](../../CRYPTO.md#verification-switches), and why only
GPG-verified repositories follow redirects, never the `sync` target, whose `Release` is read
unverified, nor `--incoming-url` → [STORAGE.md](../../STORAGE.md#construction). For `sync`, once the
target holds a dated `Release`, the freshness check keeps a replayed older one out, which
`--allow-release-rollback` gives up; other commands do not check `Release` freshness →
[CRYPTO.md](../../CRYPTO.md#release-freshness). Allow only hosts whose DNS you trust: txstore never
checks what a name resolves to, so an allowed host pointing inside your network is followed; more →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#redirect-residual-risks).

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
anything outside them counts as an orphan and is deleted → [CONFIG.md](../../CONFIG.md#check).
`--max-delete-percent` does not apply to `check --fix`, which deletes every orphan it finds →
[CONFIG.md](../../CONFIG.md#check); run `check` without `--fix` first after changing the selection.
The deletions are recorded, so `revert` can undo them → [Transaction history](#transaction-history).
A fix that leaves errors behind still commits its deletions and exits 1 →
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
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.5/STORAGE.md#retention).

## Further reading

- [CONFIG.md](../../CONFIG.md) for every flag, environment variable, and default.
- [VALIDATION.md](../../VALIDATION.md) for source strings, URL schemes, pattern rules, and
  `--redirect-targets` entries.
- [STORAGE.md](../../STORAGE.md) for backends, transactions, history, and which repositories follow
  redirects.
- [CRYPTO.md](../../CRYPTO.md) for GPG verification, signing, and checksum policy.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) for the exit messages you will see.
- [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.5/CONFIG.md#tls-trust) for S3 and
  HTTP CA trust.
- [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#http-redirects)
  for which redirects are followed, and its
  [residual risks](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#redirect-residual-risks).
