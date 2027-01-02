# debkit roadmap

Planned releases, deferred work, and places the code does not yet meet a contract. Shipped work →
[CHANGELOG.md](CHANGELOG.md). Nothing here is dated or committed.

## Releases

| Version | Goal | Blocked by |
| -- | -- | -- |
| 0.2.0 | Debian package `debkit` | txstore 0.2.0 and its Debian package |

## Backlog

Unscheduled and unordered work, each row waiting on a trigger. Promote a row to a release when its
trigger fires or the work is planned; drop it when it no longer applies.

### Features

Changes a user of the CLI or of a published repository would see.

| Feature | Revisit when | Area |
| -- | -- | -- |
| Source packages under a dist's own `dists/<dist>/` tree; a `Sources` `Directory` there is still refused, while binary packages there are mirrored | A source repository publishes its source packages there | [VALIDATION.md](VALIDATION.md#filename-safety) |
| `insert` and `remove` of source packages; `insert` refuses them and `remove` keeps their payloads today | A user publishes source packages, or the `IndexKind` work starts | [VALIDATION.md](VALIDATION.md#sources-stanzas) |
| `brief` output that never fails on a storage key with bytes that are not UTF-8: stdout encodes strictly, so `prune` printing such a footmark path on Linux exits through the uncaught-exception hook | An FS repository holds such a key, or the `brief` printers share one helper | [CONFIG.md](CONFIG.md#output-flag) |
| Mirror `by-hash/` indices | A mirror's clients rely on `Acquire-By-Hash` | [VALIDATION.md](VALIDATION.md#repository-index-paths) |
| Decode a `.zst` `control.tar` in process with `compression.zstd`, capped by `ZstdDecompressor.decompress(max_length=…)`, replacing the `zstd` subprocess and the `zstd` binary prerequisite | `requires-python` rises to 3.14, once Debian testing no longer ships Python 3.13 | [VALIDATION.md](VALIDATION.md#object-sizes) |
| Require `SHA256` or `SHA512` for payload, index, and shared-root replace decisions, so a `SHA1`-only record no longer verifies | A mirrored source publishes `SHA1`-only records, or a publisher is not trusted with its own payloads | [CRYPTO.md](CRYPTO.md#checksums) |
| A key length limit, per segment and in all, in txstore's unsafe-key rule, so an over-long key a Release or index names is dropped and logged like an unsafe one instead of failing the run with `StorageException` (Generic); debkit caps only an architecture token's length (`ARCH_MAX`) | A source lists an over-long key, or txstore adds the limit | [VALIDATION.md](VALIDATION.md#filename-safety) |
| Signer fingerprint pinning per source | One keyring must serve several sources | [CRYPTO.md](CRYPTO.md#gpg) |
| Opt-in uploader keyring (`--changes-keyring`) that `insert` verifies a clearsigned `.changes` against, separate from the keyring that verifies and signs Releases | An incoming storage is writable by anyone the operator does not trust to publish | [CRYPTO.md](CRYPTO.md#verification-failures) |
| A record of the listed indices a sync leaves out, so a dist mirrored without one of its architectures, declared or not, stops holding back the other dists of its root. Today its absent index reads as damage, so they delete nothing in `pool/`, and a sync that has to replace a held package fails. A missing or outdated record has to read as damage too | A user keeps a mirror of fewer architectures beside another dist in one root | [VALIDATION.md](VALIDATION.md#index-selection) |
| Shared root rules that cover flat repositories. Today a `check --fix`, `remove`, or `sync` of a flat repository can delete a package another repository of the same root lists, a dist under `dists/` or another flat one, and one of such a dist can delete a package only a flat repository lists | A user keeps a flat repository beside another repository in one root | [VALIDATION.md](VALIDATION.md#index-selection) |

### Internal design

Restructuring a user would not see.

| Change | Revisit when | Area |
| -- | -- | -- |
| Typed settings object passed to actions instead of the argparse `Namespace`; it also carries the parsed `--architectures` and `--indices-exclude` selection `_selection()` returns as a tuple | An action is called from Python rather than the CLI | [STRUCTURE.md](STRUCTURE.md#dependencies) |
| Immutable `RepoParams` holding location only, with the run's `VerifyPolicy` passed to `Repo*` beside it instead of the `verify_gpg` and `verify_digests` fields | The typed settings work starts, or a second caller builds `RepoParams` | [CRYPTO.md](CRYPTO.md#verification-switches) |
| Resolve `VerifyPolicy` once per run and pass it to every `verify_policy(pars)` caller: `cli.main()`, `parse_cli()`, `Action.__init__`, `open_storage()`, `attach_storage_repo()`, and `redirect_policy()` | The typed settings work starts | [CRYPTO.md](CRYPTO.md#verification-switches) |
| One command table (name, help, flag registration, action class and method) driving both the `argparser.py` subparsers and the `cli.main()` dispatch, so a command is added in one place | A new subcommand, or the typed settings work starts | [STRUCTURE.md](STRUCTURE.md#dependencies) |
| One deb822 stanza reader for `Release`, `.changes`, and `Sources`, which still read through the email parser into a `FieldMap`, with the repeated-field and blank-line rules as its parameters | A fourth stanza rule diverges between the email parser and `debian.deb822` | [VALIDATION.md](VALIDATION.md#release-fields) |
| `recorded_write` reads the transaction outcome from txstore (failed step, whether the commit changed anything) instead of inferring it from where an exception crosses `maybe_transaction`'s `yield`, so the commit note and `Transaction closed.` become exact | txstore's `maybe_transaction` reports its outcome | [STORAGE.md](STORAGE.md#transaction-outcome) |
| `ReleaseKey`/`StoragePath` NewTypes and a coordinate-aware `Packages` owning its component, arch, and codec | A fifth raw `component.packages` walk outside `Component`, or `IndexKind` or `Layout` starts | [STRUCTURE.md](STRUCTURE.md#layout) |
| `Repo.slots()` iterator over the coordinate-aware `Packages`, replacing the hand-written component and arch walks in `repo/__init__.py`, `repo/repo_rw.py`, `repo/shared_root.py`, and `ActionPkgView`, resolving the component and arch selection once, loading a dist's root Release once for all its heads, and renaming `Packages.packages` | The coordinate-aware `Packages` lands | [STRUCTURE.md](STRUCTURE.md#layout) |
| `ActionInsert.insert` placement into `RepoRW` | The `IndexKind` work starts | [STYLE.md](STYLE.md#layers) |
| Repo-level sync use case, so `ActionSync` keeps only the CLI wiring | An action is called from Python, or the typed settings work starts | [STYLE.md](STYLE.md#layers) |
| `SyncPlanner(source, target, listing)` returning the `SyncPlan`, so `RepoSync` keeps only the transfer, with an optional listing replacing the `existing_files`/`can_list` pair | The `ActionSync` sync policy moves into a repo-level use case, or `RepoSync` gains a second caller | [STRUCTURE.md](STRUCTURE.md#layout) |
| `ComponentRelease` split out of `Release`, so `load_component` and `setup_component` cannot be called on a `RootRelease` | A third Release role, or a caller of either method on the root | [STRUCTURE.md](STRUCTURE.md#layout) |
| One listed-file reader (listing, `exists`, capped read, digest check over its record set, the cap exception class as a parameter) shared by `load_component` and `Packages`, with a `HexDigests` accessor replacing the raw `digests` membership and record lookups | A third listed-file reader, or the `ComponentRelease` split starts | [VALIDATION.md](VALIDATION.md#index-loading) |
| One parsed Release key (component, index kind, arch) read by `listed_slots`, `RootRelease.listed_arch_tokens`, and the sync component split, which today parse a key two ways: `parse_listed_index` and `ComponentNames.split` | A third way to parse a Release key, or the `IndexKind` work starts | [VALIDATION.md](VALIDATION.md#index-selection) |
| `IndexKind` value object owning the arch directory, index name, container class, and writability, replacing the `SOURCE_ARCH` comparisons | A second index kind is written, or `insert` of source packages starts | [STRUCTURE.md](STRUCTURE.md#dependencies) |
| `insert` reads each `.deb` control from the stored copy after its `.changes` digest check, so the index stanza and the verified payload come from one read | The pool key no longer needs the control before the transfer | [CRYPTO.md](CRYPTO.md#verification-failures) |
| `Layout` value object (componented, flat, rootless flat) owning the index prefix, component slot, component Release, `Components` field, pool-key rules, purge scope, and a flat layout's one index shared by every arch slot under the empty arch, replacing the `is_flat`/`is_real_dist` branches and the identity dedup in `Component.containers()` | A new layout is added, a fourth method branches on all three layouts, or the `IndexKind` work starts | [VALIDATION.md](VALIDATION.md#repository-index-paths) |
| `GnuPG.verify` split into an inline and a detached method, and `RootRelease._verify_gpg` with it, instead of the optional `detach_sign` that selects the mode | A second production caller of `GnuPG.verify`, or a rule only a detached `Release.gpg` needs | [CRYPTO.md](CRYPTO.md#gpg) |
| Cleartext message parsing (`cleartext_body`, `canonical_text`, the armor decoding) moved out of `repo/gnupg.py` into its own module with its own format error | A third caller of `cleartext_body` outside `repo/gnupg.py`, or another signed file format is read | [STRUCTURE.md](STRUCTURE.md#layout) |

## Known deviations

Implementation that does not yet meet a root contract. Contracts link here instead of carrying
TODOs; remove a row when the code meets the rule. `Fix` names the release or backlog row that closes
the deviation by its first words and links its section; `—` means none is recorded.

| Contract | Deviation | Source | Fix |
| -- | -- | -- | -- |
| [STYLE.md](STYLE.md#logging) | A storage error carries the whole key in its message, which txstore's FS and S3 backends build, so an exception wrapping one is as long as that key; the log handler cuts the line, not the exception text. | txstore `_fs_paths.py`, `storage_fs.py`, `storage_s3.py`, `transaction.py`; `repo/component.py` `Component.load`, `repo/debfile.py` `DebFile.__init__` | — |
| [VALIDATION.md](VALIDATION.md#field-names) | A `Packages` stanza and a `.deb` control file are read through `debian.deb822`, which folds names with `str.lower()` and keeps the first spelling, so a name with the Kelvin sign, as `Pac\u212aage`, merges with `Package` where apt keeps them apart: after `Package` it replaces its value, and before it `Package` reads as missing, so the stanza or upload is refused. | `repo/package.py` `Package.parse`, `repo/debfile.py` `DebFile.get_package` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | Indices the source Release lists below a head that is a selected component followed only by index directories, as `main/binary-amd64/binary-amd64/Packages`, split at that component, so they are mirrored while no `Component` loads their payloads. | `repo/index_selection.py` `ComponentNames.split` | — |
| [STYLE.md](STYLE.md#performance) | The shared root loads each listed head of another dist as its own `Repo`, which reads and parses that dist's root Release again, so the cost grows with the square of its listed heads: about 5 s for 1 000. | `repo/shared_root.py` `_claims_of` | `Repo.slots()` iterator → [internal design](#internal-design) |
| [STYLE.md](STYLE.md#performance) | Loading an index with no readable form held scans every root Release key for its other forms, so the cost grows with the missing indices times the keys: under 20 ms for 40 missing indices and 10 000 keys, about 0.5 s for 3 000 and 9 000. | `repo/packages.py` `compressed_forms` | — |
| [VALIDATION.md](VALIDATION.md#sources-stanzas) | Read-only-ness on the insert path is inferred per call site: `RepoRW.binary_archs` filters on the source architecture, and the `.changes` and control-field checks refuse it before the transfer. `remove` and `save` already rely on `Sources` returning the base contract's "nothing changed"; a read-only base shared by `Packages` and `Sources` would own insert too. | `repo/repo_rw.py` `RepoRW.binary_archs`, `action/action_pkg.py` `ActionInsert._target_archs` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | A dist nested in another's tree, as `dists/bookworm/mongodb-org/8.0/` in `dists/bookworm/`, reads as part of the outer dist: a sync of the outer dist writes the binary packages its index lists under the nested tree, over any copy the nested dist holds there (#32). | `repo/params.py` `RepoParams.is_own_tree_payload` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | The payloads a nested dist lists are not read as another dist's: a sync or `remove` of any dist of the root deletes a payload it drops that only the nested dist still lists (#32). | `repo/shared_root.py` `shared_root_claims` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | A sync of a nested dist or of its outer dist, `--indices-only` included, deletes an index the other still lists, when it drops that index, or does not select it and its source's Release lists other bytes than the held ones (#32). | `repo/repo_sync.py` `RepoSync._dropped_indices`, `RepoSync._stale_indices` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | `check --fix` of the outer dist deletes a nested dist's Release, indices, and the payloads only it lists as orphans; one of any other dist of the root deletes those payloads outside the nested tree (#32). | `repo/shared_root.py` `unlisted_shared_root`, `shared_root_claims` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | On `fs://`, a payload path that is a symbolic link to another path in the root is judged by its own name, while storage writes and deletes its target: a sync or `check --fix` can overwrite or delete a package only another dist lists there. A hard link is safe. | `repo/shared_root.py` `SharedRoot`; txstore `storage_fs.py` | — |
| [VALIDATION.md](VALIDATION.md#filename-safety) | A source the operator trusts can still name a held package file: a sync overwrites it with the source's bytes, and a later one deletes it once the stanza is gone. A componented sync does so only to a file no other dist lists, as a flat repository's `.deb` or a published tarball; a flat sync reads no other dist's claims, so also to one a dist of the same root lists. | `repo/repo_sync.py` `_settle_overwrites`, `repo/shared_root.py` `shared_root_claims` | — |
| [STYLE.md](STYLE.md#layers) | `ActionInsert.insert` places each `.deb` in the pool, caps its reads at its `.changes` `Size`, checks it against its `.changes` digest, and refuses other bytes under a held pool key through `RepoRW.held_digests`, repo logic an action does not own. | `action/action_pkg.py` `ActionInsert.insert` | `ActionInsert.insert` placement into `RepoRW` → [internal design](#internal-design) |
| [CRYPTO.md](CRYPTO.md#verification-failures) | `insert` builds the index stanza from a first read of each `.deb` and checks its `.changes` digest on the transfer, a second read, so an incoming-storage writer racing the two could pair other control fields with the verified payload. | `action/action_pkg.py` `ActionInsert.insert` | `insert` reads each `.deb` control from the stored copy → [internal design](#internal-design) |
| [STYLE.md](STYLE.md#layers) | `ActionSync` decides the sync policy itself: the target reset after a checksum failure, the freshness floors of each pass, and the verify-before-sync order. | `action/action_sync.py` `sync`, `_load_target`, `_sync_until_settled` | Repo-level sync use case → [internal design](#internal-design) |
| [VALIDATION.md](VALIDATION.md#repository-index-paths) | `by-hash/` objects are not mirrored because the root `Release` does not list them; an apt client of a mirror whose `Release` advertises `Acquire-By-Hash: yes` falls back to the canonical index path after a 404. | `repo/__init__.py` `Repo._get_indices` | Mirror `by-hash/` indices → [features](#features) |
| [VALIDATION.md](VALIDATION.md#object-sizes) | An upload inserted with `--deb-filename`, without digest verification, or listed in its `.changes` with no usable `Size`, on a backend that cannot seek, is read whole with `storage.get` before the control caps apply, since no checked `Size` bounds it and python-debian's `ArFile` seeks; only the backend bounds its size. | `repo/debfile.py` `DebFile._read_control` | — |
| [SETUP.md](SETUP.md#dependency-policy) | `.github/debian-test.sh`, run by `make debian-test` locally and in CI, installs txstore from PyPI, since Debian does not package it yet; every other dependency comes from apt. | `.github/debian-test.sh` | Release 0.2.0 → [releases](#releases) |
