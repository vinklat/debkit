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
| Case-insensitive `Release` field names, as Debian Policy 5.1 requires; the email parser matches case-sensitively, so a lowercase `sha256:` block is ignored | A source publishes lowercase field names, or the deb822 reader work starts | [VALIDATION.md](VALIDATION.md#release-fields) |
| `brief` output that never fails on a storage key with bytes that are not UTF-8: stdout encodes strictly, so `prune` printing such a footmark path on Linux exits through the uncaught-exception hook | An FS repository holds such a key, or the `brief` printers share one helper | [CONFIG.md](CONFIG.md#output-flag) |
| Mirror `by-hash/` indices | A mirror's clients rely on `Acquire-By-Hash` | [VALIDATION.md](VALIDATION.md#repository-index-paths) |
| Decode a `.zst` `control.tar` in process with `compression.zstd`, capped by `ZstdDecompressor.decompress(max_length=…)`, replacing the `zstd` subprocess and the `zstd` binary prerequisite | `requires-python` rises to 3.14, once Debian testing no longer ships Python 3.13 | [VALIDATION.md](VALIDATION.md#object-sizes) |
| Require `SHA256` or `SHA512` for payload, index, and shared-root replace decisions, so a `SHA1`-only record no longer verifies | A mirrored source publishes `SHA1`-only records, or a publisher is not trusted with its own payloads | [CRYPTO.md](CRYPTO.md#checksums) |
| A key length limit, per segment and in all, in txstore's unsafe-key rule, so an over-long key a Release or index names is dropped and logged like an unsafe one instead of failing the run with `StorageException` (Generic); debkit caps only an architecture token's length (`ARCH_MAX`) | A source lists an over-long key, or txstore adds the limit | [VALIDATION.md](VALIDATION.md#filename-safety) |
| Signer fingerprint pinning per source | One keyring must serve several sources | [CRYPTO.md](CRYPTO.md#gpg) |
| Opt-in uploader keyring (`--changes-keyring`) that `insert` verifies a clearsigned `.changes` against, separate from the keyring that verifies and signs Releases | An incoming storage is writable by anyone the operator does not trust to publish | [CRYPTO.md](CRYPTO.md#verification-failures) |

### Internal design

Restructuring a user would not see.

| Change | Revisit when | Area |
| -- | -- | -- |
| Typed settings object passed to actions instead of the argparse `Namespace`; it also carries the parsed `--architectures` and `--indices-exclude` selection `_selection()` returns as a tuple | An action is called from Python rather than the CLI | [STRUCTURE.md](STRUCTURE.md#dependencies) |
| Immutable `RepoParams` holding location only, with the run's `VerifyPolicy` passed to `Repo*` beside it instead of the `verify_gpg` and `verify_digests` fields | The typed settings work starts, or a second caller builds `RepoParams` | [CRYPTO.md](CRYPTO.md#verification-switches) |
| Resolve `VerifyPolicy` once per run and pass it to every `verify_policy(pars)` caller: `cli.main()`, `parse_cli()`, `Action.__init__`, `open_storage()`, `attach_storage_repo()`, and `redirect_policy()` | The typed settings work starts | [CRYPTO.md](CRYPTO.md#verification-switches) |
| One deb822 stanza reader and writer for `Release`, `.changes`, and `Sources`, which still read through the email parser, with the repeated-field and blank-line rules as its parameters | A fourth stanza rule diverges between the email parser and `debian.deb822` | [VALIDATION.md](VALIDATION.md#release-fields) |
| `recorded_write` reads the transaction outcome from txstore (failed step, whether the commit changed anything) instead of inferring it from where an exception crosses `maybe_transaction`'s `yield`, so the commit note and `Transaction closed.` become exact | txstore's `maybe_transaction` reports its outcome | [STORAGE.md](STORAGE.md#transaction-outcome) |
| `ReleaseKey`/`StoragePath` NewTypes and a coordinate-aware `Packages` owning its component, arch, and codec | A fifth raw `component.packages` walk outside `Component`, or `IndexKind` or `Layout` starts | [STRUCTURE.md](STRUCTURE.md#layout) |
| `Repo.slots()` iterator over the coordinate-aware `Packages`, replacing the hand-written component and arch walks in `repo/__init__.py`, `repo/shared_root.py`, and `ActionPkg`, resolving the component and arch selection once, loading a dist's root Release once for all its heads, and renaming `Packages.packages` | The coordinate-aware `Packages` lands | [STRUCTURE.md](STRUCTURE.md#layout) |
| Split `ActionPkg` into its read-only views, `ActionInsert`, and `ActionRemove`, and `ActionHistory` per subcommand, as `ActionSync` and `ActionCheck` are, so no action reads its subcommand's flags as optional | The typed settings work starts, or the `ActionPkg.insert` placement moves into `RepoRW` | [STRUCTURE.md](STRUCTURE.md#layout) |
| `ActionPkg.insert` placement into `RepoRW` | The `IndexKind` work starts | [STYLE.md](STYLE.md#layers) |
| Repo-level sync use case, so `ActionSync` keeps only the CLI wiring | An action is called from Python, or the typed settings work starts | [STYLE.md](STYLE.md#layers) |
| `SyncPlanner(source, target, listing)` returning the `SyncPlan`, so `RepoSync` keeps only the transfer, with an optional listing replacing the `existing_files`/`can_list` pair | The `ActionSync` sync policy moves into a repo-level use case, or `RepoSync` gains a second caller | [STRUCTURE.md](STRUCTURE.md#layout) |
| `ComponentRelease` split out of `Release`, so `load_component` and `setup_component` cannot be called on a `RootRelease` | A third Release role, or a caller of either method on the root | [STRUCTURE.md](STRUCTURE.md#layout) |
| One listed-file reader (listing, `exists`, capped read, digest check over its record set, the cap exception class as a parameter) shared by `load_component` and `Packages`, with a `HexDigests` accessor replacing the raw `digests` membership and record lookups | A third listed-file reader, or the `ComponentRelease` split starts | [VALIDATION.md](VALIDATION.md#index-loading) |
| `IndexSelection` value object holding the component names, the selected and known architectures, and the exclude globs, replacing the `select_index_entry` closure in `Repo._get_indices` and the `None` flat-repo branch | A second caller of `select_index_entry`, or the `Layout` work starts | [VALIDATION.md](VALIDATION.md#index-selection) |
| One parsed Release key (component, index kind, arch) read by `_listed_slots`, `RootRelease.listed_arch_tokens`, and the sync component split, which today parse a key two ways: `parse_listed_index` and `ComponentNames.split` | A third way to parse a Release key, or the `IndexKind` work starts | [VALIDATION.md](VALIDATION.md#index-selection) |
| `IndexKind` value object owning the arch directory, index name, container class, and writability, replacing the `SOURCE_ARCH` comparisons | A second index kind is written, or `insert` of source packages starts | [STRUCTURE.md](STRUCTURE.md#dependencies) |
| `insert` reads each `.deb` control from the stored copy after its `.changes` digest check, so the index stanza and the verified payload come from one read | The pool key no longer needs the control before the transfer | [CRYPTO.md](CRYPTO.md#verification-failures) |
| `Layout` value object (componented, flat, rootless flat) owning the index prefix, component slot, component Release, `Components` field, pool-key rules, and a flat layout's one index shared by every arch slot under the empty arch, replacing the `is_flat`/`is_real_dist` branches and the identity dedup in `Component.containers()` | A new layout is added, or the `IndexKind` work starts | [VALIDATION.md](VALIDATION.md#repository-index-paths) |
| One key classifier: each key a Release or index names gets exactly one role (index, payload, root Release form, or skipped) from one table-tested function, replacing `is_index_tree_key`, `is_own_tree_payload`, the Release-ownership checks, and the `shared_root.py` own-tree prefix | A second rule on keys under `dists/`, as nested-dist refusal (#32) or a sync deletion model change | [VALIDATION.md](VALIDATION.md#filename-safety) |
| One key canonicalization at ingest: `.` segments, letter case, and Unicode normalization are settled once, before any key rule, so a rule matches each key in one form | A source whose keys differ from a rule only in case or form, or the key classifier starts | [VALIDATION.md](VALIDATION.md#filename-safety) |
| A `Filename` a `Packages` stanza names but a safety skip drops is never purged: the parser returns the skipped keys and the purge subtracts them, so a new skip rule cannot delete what an index lists, as #25 did | A new `Packages` skip rule, or the key classifier lands | [VALIDATION.md](VALIDATION.md#filename-safety) |

## Known deviations

Implementation that does not yet meet a root contract. Contracts link here instead of carrying
TODOs; remove a row when the code meets the rule. `Fix` names the release or backlog row that closes
the deviation by its first words and links its section; `—` means none is recorded.

| Contract | Deviation | Source | Fix |
| -- | -- | -- | -- |
| [STYLE.md](STYLE.md#logging) | A storage error carries the whole key in its message, which txstore's FS and S3 backends build, so an exception wrapping one is as long as that key; the log handler cuts the line, not the exception text. | txstore `_fs_paths.py`, `storage_fs.py`, `storage_s3.py`, `transaction.py`; `repo/component.py` `Component.load`, `repo/debfile.py` `DebFile.__init__` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | Indices the source Release lists below a head that is a selected component followed only by index directories, as `main/binary-amd64/binary-amd64/Packages`, split at that component, so they are mirrored while no `Component` loads their payloads. | `repo/index_selection.py` `ComponentNames.split` | — |
| [STYLE.md](STYLE.md#performance) | The shared root loads each listed head of another dist as its own `Repo`, which reads and parses that dist's root Release again, so the cost grows with the square of its listed heads: about 5 s for 1 000. | `repo/shared_root.py` `_claims_of` | `Repo.slots()` iterator → [internal design](#internal-design) |
| [VALIDATION.md](VALIDATION.md#sources-stanzas) | Read-only-ness on the insert path is inferred per call site: `RepoRW.binary_archs` filters on the source architecture, and the `.changes` and control-field checks refuse it before the transfer. `remove` and `save` already rely on `Sources` returning the base contract's "nothing changed"; a read-only base shared by `Packages` and `Sources` would own insert too. | `repo/repo_rw.py` `RepoRW.binary_archs`, `action/action_pkg.py` `_target_archs` | — |
| [VALIDATION.md](VALIDATION.md#index-selection) | A dist nested in another's tree, as `dists/bookworm/mongodb-org/8.0/` in `dists/bookworm/`, reads as part of the outer dist: a sync of the outer dist writes the binary packages its index lists under the nested tree, over any copy the nested dist holds there, and a sync or `check --fix` deletes the nested Release, indices, and the payloads only it lists as orphans (#32). | `repo/params.py` `RepoParams.is_own_tree_payload`, `repo/shared_root.py` `unlisted_shared_root`, `shared_root_claims` | — |
| [STYLE.md](STYLE.md#layers) | `ActionPkg.insert` places each `.deb` in the pool, caps its reads at its `.changes` `Size`, checks it against its `.changes` digest, and refuses other bytes under a held pool key through `RepoRW.held_digests`, repo logic an action does not own. | `action/action_pkg.py` `insert` | `ActionPkg.insert` placement into `RepoRW` → [internal design](#internal-design) |
| [CRYPTO.md](CRYPTO.md#verification-failures) | `insert` builds the index stanza from a first read of each `.deb` and checks its `.changes` digest on the transfer, a second read, so an incoming-storage writer racing the two could pair other control fields with the verified payload. | `action/action_pkg.py` `insert` | `insert` reads each `.deb` control from the stored copy → [internal design](#internal-design) |
| [STYLE.md](STYLE.md#layers) | `ActionSync` decides the sync policy itself: the target reset after a checksum failure, the freshness floors of each pass, and the verify-before-sync order. | `action/action_sync.py` `sync`, `_load_target`, `_sync_until_settled` | Repo-level sync use case → [internal design](#internal-design) |
| [VALIDATION.md](VALIDATION.md#repository-index-paths) | `by-hash/` objects are not mirrored because the root `Release` does not list them; an apt client of a mirror whose `Release` advertises `Acquire-By-Hash: yes` falls back to the canonical index path after a 404. | `repo/__init__.py` `Repo._get_indices` | Mirror `by-hash/` indices → [features](#features) |
| [VALIDATION.md](VALIDATION.md#object-sizes) | An upload inserted with `--deb-filename`, without digest verification, or listed in its `.changes` with no usable `Size`, on a backend that cannot seek, is read whole with `storage.get` before the control caps apply, since no checked `Size` bounds it and python-debian's `ArFile` seeks; only the backend bounds its size. | `repo/debfile.py` `DebFile._read_control` | — |
| [SETUP.md](SETUP.md#dependency-policy) | `.github/debian-test.sh`, run by `make debian-test` locally and in CI, installs txstore from PyPI, since Debian does not package it yet; every other dependency comes from apt. | `.github/debian-test.sh` | Release 0.2.0 → [releases](#releases) |
