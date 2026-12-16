# Validation contract

Owns: input constraints at the CLI, environment, storage-URL, and `RepoParams` boundaries,
path-safety rules, and the sync index selection, including which selected entries a sync copies,
skips, or recopies. Routing → [AGENTS.md](AGENTS.md#canonical-sources).

## Principles

- Validate at the boundary that first receives the value: CLI parser, `DEBKIT_*` variable, storage
  URL, or `RepoParams`.
- Reject unknown schemes and malformed source strings early.
- Failures use `EXCEPTIONS.md` classes, written below as `Exception (group)`; CLI type converters
  raise `ArgumentTypeError` (Usage) → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups).
- Variable resolution and rejected values → [CONFIG.md](CONFIG.md#resolution).

## Storage URLs

Implemented by `storage_url()` in `action/__init__.py` for `--target-url`, `--source-url`, and
`--incoming-url`; txstore validates what it receives →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#storage-urls),
including HTTP joins and the S3 path split.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Bare path | A value without `://` is a filesystem path, made absolute against the working directory and prefixed with `fs://`; any other value passes to txstore unchanged. | — |
| `fs://` | The path is absolute: `fs:///srv/repo`. | `fs://relative` → `RepoParamsException` (Generic) |
| Schemes | `fs`, `s3`, `http`, `https`, from txstore's `get_supported_schemes()`. | Other scheme → `RepoParamsException` (Generic) |
| Other refusal | Any other URL txstore refuses fails the same way: `open_storage()` wraps txstore's `ValueError`. | → `RepoParamsException` (Generic) |

## Redirect targets

Implemented by `redirect_targets_type()` in `argtypes.py` for `--redirect-targets`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| List | Comma-separated, whitespace around an entry dropped; a comma in a prefix is written `%2C`. | Empty entry → `ArgumentTypeError` (Usage) |
| Entry | Validated and matched by txstore → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#redirect-allow-list-entries) | Entry txstore refuses → `ArgumentTypeError` (Usage) with txstore's message |

## Debian source strings

Implemented by `RepoParams.from_deb_source()` in `repo/params.py`. Format is
`<url> <dist> [<component> ...]`; repeated whitespace is collapsed and surrounding whitespace is
stripped before parsing.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Field count | At least two fields. | → `RepoParamsException` (Generic) |
| Flat repository | Two fields: `url`, `dist`; no components; `is_flat=True`; `indices_prefix=""`. | — |
| Componented repository | Three or more fields: `url`, `dist`, components; `indices_prefix="dists/<dist>"`. | — |
| Input type | A string. | Non-string → `RepoParamsException` (Generic) |
| Names | A componented source's dist and every component pass `is_safe_name()`: non-empty, not `.`, and the [unsafe-key rule](#filename-safety); `/` is allowed, as in `updates/main`. A flat dist names a directory only when it is a real dist. | → `RepoParamsException` (Generic) |
| `--component` | `component_type()` in `argtypes.py` applies the same rule and also refuses whitespace, which the root Release `Components` field it is written to cannot hold. | → `ArgumentTypeError` (Usage) |
| Release `Components` token | A root Release token follows the same rule, then the [index directory and depth token rules](#index-selection). | Dropped and logged |

## Distribution names

Implemented by `RepoParams.is_real_dist()`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Real dist | Matches `^[A-Za-z0-9]+$`; the empty string names no directory. | — |
| Not real | Contains `/`, `-`, `_`, whitespace, or non-ASCII characters. | Treated as a path-like dist, not an error |

## Repository index paths

Built by `RepoParams.indices_path()` from the layout prefix, component, and inner path.

| Layout | Prefix applied to an index path |
| -- | -- |
| Componented | `dists/<dist>/<component>/`, as in `dists/<dist>/main/binary-<arch>/Packages[.<compression>]` or `dists/<dist>/main/source/Sources[.<compression>]` |
| Flat | `<dist>/`, as in `<dist>/Packages[.<compression>]` |
| Rootless flat | None, as in `Packages[.<compression>]` |
| Componented, no component | `dists/<dist>/`, as in `dists/<dist>/Contents-<arch>[.<compression>]` at the dists root |
| No dist | None, as in `<component>/binary-<arch>/Packages[.<compression>]` |
| Architecture directory | `binary-<arch>/` for a binary architecture, `source/` for the source one; built by `RepoParams.arch_dir()` |
| Package index inner path | `Packages` and `Sources` compose `arch_dir()` and `index_name()` into one inner path, read and write alike |
| Compression preference | `Packages` and `Sources` discovery follows the codec order in `repo/compress.py`, the uncompressed index last; a save rewrites every form discovery found |
| Release files | Root `Release`, `Release.gpg`, and `InRelease`, and the per-component `Release` under the architecture directory (`binary-<arch>/` or `source/`), come from `indices_path()`, read and write alike |
| Component Release | Only a componented repo reads or writes a per-component `Release`; its component and architecture are non-empty; an empty one is a programming error, an uncaught `ValueError`. |
| Flat component | A flat layout has one component slot: the first `Components` token kept by the [Release `Components` token](#debian-source-strings) and [index selection](#index-selection) token rules, `/` when none is kept; further tokens are dropped, logged as a warning. Insert joins it whatever `--component` says. |
| Missing Components field | A componented repository whose source string names no components and whose root Release has no `Components` field selects the flat slot `/`, logged as a warning; components the source string names read no field and log nothing. |
| Flat Components field | A new flat repository is set up without `Components`; a save never rewrites the field, so a loaded one is kept. |
| Componented Components field | A save keeps every token the loaded field lists, in order, even one the load did not select or dropped, and appends a component the run created. |
| Flat pool key | `--component` still names the pool key of a flat insert → [Filename safety](#filename-safety). |
| Flat index | Every arch slot of a flat component shares one `Packages` container, and one `Sources` container, since the layout names one file whatever the arch; it is saved once. |
| Flat index report | `stats` and `dump` report a flat arch slot as its arch and `all` packages, as a componented `binary-<arch>/` index lists them. |
| Flat arch-less package | A package with no `Architecture` is in every flat arch slot. |
| Flat payload plan | A flat sync copies its one index whole, so the package diff and the payload plan read the whole index whatever `--architectures` selects. |
| Release key | `RepoParams.release_key()` inverts the layout prefix: it strips exactly what `indices_path()` prepends |

Every other index, `Contents`, `Translation`, dep11, and `Commands` among them, is reached through
its Release-listed path rather than a built one.

## Index selection

Implemented by `select_index_entry()` in `repo/index_selection.py`; `RootRelease.component_tokens()`
applies the index directory and depth token rules to the `Components` field. The sync index set is
the Release-listed paths, filtered by these rules and by the exclude globs below. Publication is
settled per entry by its transfer; the source is never probed.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Component | A key's component is the longest selected or nested component it starts with, followed by `/`, as `updates/main` | — |
| Nested component | A head before a listed `binary-<arch>/` or `source/` index, below a selected component, as `main/debug` below `main` | — |
| Nesting ignores `Components` | Nesting reads listed heads, not `Components`, so a nested component it leaves out still owns its keys | — |
| Heads never select | A head only moves a key out of the selection, never into it | — |
| Selection without a source string | The root Release `Components` tokens are the selected names, so a nested component one names is mirrored | — |
| Directory without indices | A directory no listed binary or source index sits directly below nests nothing; unless the selection names it, its keys stay under the component above it, as `main/i18n` keeps the translations of `main` | — |
| Listed index below a directory | A binary or source index the Release lists directly below `main/i18n` nests it like any head, whether or not the index exists | — |
| Nested directory orphans | Keys of a directory nested that way leave `main`, so a held copy purges as an orphan → [CONFIG.md](CONFIG.md#check) | — |
| Index directory component | A `Components` token with a `/` whose last segment is an index directory, `binary-<arch>` or `source`, as `main/binary-amd64`, is not a component, so it cannot claim a file the component above it loads | → dropped, logged as a warning |
| Index directory head | A listed head ending in an index directory nests its longest prefix not ending in one, when that prefix is below a selected component: `main/x/binary-amd64` nests `main/x`, `main/binary-amd64` nests nothing | — |
| Component depth | A `Components` token deeper than `MAX_COMPONENT_SEGMENTS` (8) `/` segments is not a component | → dropped, logged as a warning |
| Head depth | A listed head is cut to `MAX_COMPONENT_SEGMENTS` segments below the selected component it is under, before the index directory head rule, which never trims past that component | — |
| Cut head | A cut head owns the keys under it, so a selected component of any depth keeps its nested ones, and the names a key splits against stay within `MAX_COMPONENT_SEGMENTS` segments of the deepest selected component | — |
| Component selection | A key is selected only when its component is selected, so `main/debug` stays out of a source string selecting `main`; a key with a `/` under no selected or nested component is dropped | — |
| Selected index directory | A name the source string selects splits like any other, whatever its last segment, so selecting `main/source` beside `main` gives it `main/source/Sources*` | A strict load of it finds no index of its own → `ComponentException` (Read) |
| No component | A key with no `/`, or any key of a flat repository, belongs to no component and passes | — |
| Known architectures | The selected architectures plus every root Release token the Release token rule keeps, whatever `--architectures` selects → [Architectures](#architectures) | — |
| Architecture token | A `-<arch>` run ending at `.`, `/`, or the key end, matched only against the known architectures; where several end at one token the longest owns it | — |
| Structural rule scope | The architecture-token, source, and unparsed rules read the key below its component segment, so a component name such as `extra-armhf` or `installer-extras` never trips them | — |
| Source indices | A key under `<component>/source/`, a `Sources*` file name, or a `-source` token is selected only when `source` is a selected architecture | — |
| Unparsed index | A key under `debian-installer/` or an `installer-<arch>/` image tree whose `<arch>` is a known architecture, or one with a segment starting `Contents-udeb`, is dropped: nothing parses these, so a mirror would carry metadata for `.udeb` payloads it lacks | — |
| Unparsed index scope | The unparsed-index rule is structural, so an exclude glob cannot switch it off | — |
| Compression forms | Every compression of an index the Release lists is its own entry, uncompressed included; the rules above never prefer one form, so the mirror serves every form its signed Release names | — |
| Unpublished entry | A selected path the source does not publish stays in the set, so it is never purged from the target | — |
| Payload deletion | A payload dropped from one source index is deleted from the target only when no selected source index still lists it, so a shared `all` payload survives its removal from one architecture | — |
| Index-set removal | A path the index set holds is never a removal of the package diff, so a vanished target stanza never deletes a key the new Release lists | — |
| Shared root | A componented root may hold other dists beside the own one, sharing `pool/`: a sync, `check --fix`, or `remove` never deletes a path under another `dists/<dist>/` | — |
| Shared root payload | A sync, `check --fix`, or `remove` never deletes a payload another dist's index lists, except a corrupt one under the corrupt-payload row | — |
| Shared root payload key | A source payload key in the `dists/` tree lands only in the own `dists/<dist>/` → [Filename safety](#filename-safety) | — |
| Shared root nested tree | A sync never copies a payload into the `dists/<dist>/` tree of another dist, as `dists/bookworm/mongodb-org/8.0/` nested in `bookworm`, nor plans an index there, as one of component `mongodb-org/8.0/main`, copied this pass or not | → `RepoSyncException` (Sync), before any transfer |
| Shared root nested tree source | The nested trees come from the target listing alone, so the refusal loads no dist | — |
| Shared root ancestor index | A sync of a dist nested in another, as `bookworm/mongodb-org/8.0` in `bookworm`, never plans an index that dist's root Release lists, as one of component `mongodb-org/8.0/main` of `bookworm`, copied this pass or not; the nesting is the source dist's, whose keys are copied verbatim, whatever dist the target URL names | → `RepoSyncException` (Sync), before any transfer |
| Shared root ancestor Release | The Release of a dist holding the own tree is read unverified, since its keys only refuse; one that does not load lists nothing | → logged as a warning |
| Shared root nested tree case | A key is compared with the nested trees case-folded, as `dists/bookworm/MongoDB-Org/8.0/` | → `RepoSyncException` (Sync), before any transfer |
| Shared root unlisted copy | On a target that cannot list, a sync copies no payload into the `dists/` tree, since no nested dist is known there | → `RepoSyncException` (Sync), before any transfer |
| Shared root unlisted index | On a target that cannot list, a sync checks no index against nested trees: every own index lies in the own `dists/<dist>/` tree, so refusing them would refuse every sync | — |
| Shared root unlisted delete | On a target that cannot list, a sync deletes nothing and a check reports no orphan, since nothing held is known | — |
| Shared root payload replace | A sync overwrites a held payload whose stored digests differ from the source only when every index and root Release of every other dist that lists it records the source's bytes with a SHA digest; skipping the copy would leave the own Release naming bytes the target lacks | Another dist records other bytes or no SHA digest, or the shared root is unknown → `RepoSyncException` (Sync), before any transfer |
| Shared root held bytes | A held payload the replace rule refuses is read back first: bytes that are already the source's have their digests recorded and are kept without a copy, so an unknown shared root blocks only a real change | — |
| Shared root corrupt payload | `check --fix` deletes a payload whose bytes fail the own indices, unless a record of it in any index or root Release of another dist matches those bytes or carries no SHA digest, which cannot tell; bytes no index or Release records serve no dist, so a later sync or insert places the payload again | — |
| Shared root corrupt payload tree | `check --fix` never deletes a corrupt payload under another dist's `dists/<dist>/` tree | — |
| Shared root claims | Each other dist loads exactly the binary and source indices its root Release lists, without signature or digest checks, since its claims and the digests each of its indices records only keep paths; a flat layout has no `dists/` tree, so the shared root rules do not apply | — |
| Shared root listed keys | Every key another dist's root Release lists is claimed, one in the tree of a dist nested in it included, as `mongodb-org/8.0/main/i18n/Translation-en` of `bookworm`, even when one of its listed indices then does not load; each records the digests that Release lists for it | — |
| Shared root refused claim | A key another dist's payload-key rule refuses claims with no digest → [Filename safety](#filename-safety) | — |
| Shared root dists | Another dist is named by each listed `dists/<dist>/Release` or `InRelease`, matched in exact case, unless `<dist>` holds three or more segments and ends in an index directory, as a component's `trixie/main/binary-amd64`; `bookworm/source` names a dist | — |
| Shared root nested dist | A dist name may hold `/`, so a dist may sit inside another's tree | — |
| Shared root own tree | The own tree is `dists/<dist>/` without the tree of any dist nested in it; everything else under `dists/` is claimed | — |
| Shared root tree case | A listed key in the index tree whose first segment is not exactly `dists` is claimed → [Filename safety](#filename-safety) | — |
| Shared root components | An index key claims with its head before `binary-<arch>/` or `source/` as the component, so a component may hold `/`, as `updates/main`; the `Components` field is not read | — |
| Shared root unselected heads | Every listed head of another dist claims, selected or not | — |
| Shared root unknown | Another dist whose name is not safe, or whose Release or a listed index does not load or is missing, leaves its payloads unknown; the keys a loaded Release lists, and the payloads and refused keys of each of its indices that loads, stay claimed → [Filename safety](#filename-safety) | → nothing outside the own `dists/<dist>/` is deleted, nor a key inside it a nested dist's index may name as its payload; logged as a warning |
| Shared root unknown tree | A `dists/<x>/` tree holding paths no listed Release names, or an unlisted own-tree index or neighbour index (Shared root unlisted own index, Shared root unlisted neighbour index), leaves the root unknown | → nothing outside the own `dists/<dist>/` is deleted, nor a key inside it a nested dist's index may name as its payload; logged as a warning |
| Shared root unlisted own index | An own-tree index whose head neither a loaded own root Release lists nor the own dist selects, as one of a nested dist that lost its Release or of a component a `--indices-only` run unlisted, freezes the own tree: every listed key in it is claimed | — |
| Shared root unlisted neighbour index | An index in another dist's tree, outside any dist nested in it, whose head and index directory, `binary-<arch>` or `source`, that dist's root Release does not list, as one of a dist nested in it that lost its Release or of a component or arch it dropped, leaves that dist's payloads unknown | — |
| Shared root unloaded own Release | A sync whose own root Release did not load, missing or reset after a checksum failure, reads the heads its source Release lists and its loaded components as the own heads, since the pass writes those; `check` and `remove` need a loaded Release | — |
| Sync deletion limit | A sync deletes at most `--max-delete-percent` of its deletable objects; flag and `100` → [CONFIG.md](CONFIG.md#sync); a run at `100` logs a warning once | → `RepoSyncException` (Sync), before any transfer |
| Sync deletion limit count | Removals and orphans count together, checked once the claims are read | — |
| Sync deletion limit base | Deletable objects are the held objects outside the index set that the shared-root rows let a sync delete and no refused stanza names, so neither another dist's claims, nor what an unknown root keeps, nor a refused key dilutes the share | — |
| Sync deletion limit scope | A `sync --verify-existing` deletion of a payload whose digest does not match is not counted | — |
| Sync deletion limit run | Every pass of one sync run spends the same limit, measured against the deletable objects the first deleting pass found, so a source changing between passes gets no fresh limit | → `RepoSyncException` (Sync) |
| Absent entry | A selected path the target lacks and no parse proved is copied by a forced pass without a source probe, even when both root Releases record its digest alike: the last sync copies the Release whether or not it copied the object | Missing at the source → skipped at transfer, logged at debug, never retried |
| Absent entry recovery | An absent entry never forces the index pass, so a run with nothing else to sync copies nothing; one the source 404ed once is recovered by the next forced pass or `--indices-only` | — |
| Parse-proven entry | A selected path a load found at the source (a root Release file, a component `Packages` or `Sources` form, or the per-arch `Release` beside it) is copied without a source probe when the target lacks it: the load already found it there → [Index loading](#index-loading) | A source that stops publishing it fails the transfer → `RepoSyncException` (Sync) |
| Held entry | A selected path the target already holds is transferred without a source probe: an earlier transfer proved the source publishes it, so a changed digest is a republish. Digests both root Releases record alike settle it without a digest round trip | A source that stops publishing it fails the transfer → `RepoSyncException` (Sync) |
| Unloaded target | A target whose Release did not load, empty or reset after a checksum failure, settles no entry: agreement and stored metadata are both skipped, so every selected path it holds is copied again | — |
| Unreadable target index | A target index skipped as unreadable forces the index pass even when both root Releases are the same bytes: the plan compares the loaded packages, never the Release hashes alone → [Index loading](#index-loading) | — |
| Later pass | A pass after the source changed mid-sync reloads the target through the transaction first, so agreement compares against the Release the previous pass staged | — |
| Unsettled source | A source whose Release hash still differs after `MAX_UPDATED_REPO_RETRIES` (4) passes is not read again: the run commits the last pass, which matches the Release it loaded | Logged as a warning |
| Payload naming an index | A stanza `Filename` a Release digest block also lists is an index, not a payload: it leaves the package set, so the rules above alone decide whether it is copied or purged and selection cannot disagree with the payload copy → [CRYPTO.md](CRYPTO.md#verification-order) | Dropped from the package set and logged |
| Own-tree payload a Release lists | A stanza `Filename` naming a binary package in the own `dists/<dist>/` tree → [Filename safety](#filename-safety) stays a payload even when a Release digest block lists it, and leaves the index set instead, so the payload plan alone copies or purges it; the Release record still checks its bytes | — |
| Own-tree payload record conflict | A Release record contradicting the stanza digests of such a payload, sharing an algorithm with a different value, names other bytes than the plan compares | → RepoSyncException (Sync), before any transfer |

## Index exclude globs

| Rule | Constraint | Failure |
| -- | -- | -- |
| Value | Comma-separated `fnmatch` globs; the empty string excludes nothing | — |
| Empty token | Dropped, so `a,,b` excludes two globs | — |
| Match target | The path as the root Release lists it, relative to the layout prefix | — |
| Matching | Case-sensitive; `*` crosses `/` | — |
| Scope | Every candidate index, discovered while parsing as well as listed in the Release; the root `Release`, `Release.gpg`, and `InRelease` are never filtered | — |
| Effect | An excluded index is not mirrored, and is purged from the target as an orphan | — |

## Object sizes

Release files, stored indices, and `.changes` files are read by `read_capped()` in
`repo/compress.py` through txstore's capped `get` →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.5/STORAGE.md#storage-abi), so each
is refused before it is verified or buffered in full. Sync and insert transfers stop the same way
and leave no target object. Upload control data is capped by `_control_of()` in `repo/debfile.py`,
which decodes the `control.tar` member under a limit and walks it as a stream. "Checked" means
digest verification is on. A recorded `Size` is only as trustworthy as the metadata that lists it:
without GPG verification the source sets both a body and its `Size` →
[CRYPTO.md](CRYPTO.md#verification-switches).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Recorded `Size` | A run of at most `MAX_SIZE_DIGITS` (20) ASCII digits, read by `parse_size()` in `repo/hashes.py`. | Any other value → no `Size` recorded |
| Root Release files | `Release`, `InRelease`, and `Release.gpg` are at most `MAX_RELEASE_BYTES` (16 MiB): no signed file records their size. | → `ReleaseReadException` (Read) |
| Per-arch Release | At most the `Size` the checked root Release records, and never past `MAX_RELEASE_BYTES`. | Larger than recorded → `ChecksumException` (Distrustful); past the cap → `ReleaseReadException` (Read) |
| Stored index | At most the largest `Size` a checked root or per-arch Release records, and never past `MAX_INDICES_BYTES` (256 MiB), the decoded cap → [Index decoding](#index-decoding). | Larger than recorded → `ChecksumException` (Distrustful); past the cap → `PackagesException` (Read) |
| Stored index without a `Size` | A Release listing the index with no usable `Size` leaves only `MAX_INDICES_BYTES`. | Past the cap → `PackagesException` (Read) |
| `.changes` file | At most `MAX_CHANGES_BYTES` (4 MiB), read by `read_capped()` before `--changes-sha256` is checked. | → `ChangesException` (Read) |
| Sync transfer | At most the largest `Size` of the records `Repo.verify_checksum` checks the object against → [CRYPTO.md](CRYPTO.md#verification-order). | Larger than recorded → `ChecksumException` (Distrustful), not retried |
| Sync transfer without a `Size` | Unchecked, no record listing the object, or one listing it with no usable `Size` → no cap. | — |
| Insert payload | Each `.deb` a checked `.changes` lists is at most the `Size` it records, on its transfer and on a whole-file read by a backend that cannot seek. | Larger than recorded → `ChecksumException` (Distrustful) |
| Insert payload without a `Size` | `--deb-filename`, unchecked, or a `.changes` listing the `.deb` with no usable `Size` → no cap. | — |
| Held object digests | Digest reads of objects the target already holds (`held_digests`, `check`) stream through txstore's `get_digests` with no cap: the target is the operator's storage, and a stream buffers nothing. | — |
| Upload control data | The compressed `control.tar` member and its `control` file are each at most `MAX_CONTROL_BYTES` (4 MiB). | → `DebFileException` (Read) |
| Upload control tar | The `control.tar` decodes to at most `MAX_CONTROL_TAR_BYTES` (64 MiB), which also bounds its member count; it is uncompressed, `.gz`, `.xz`, `.bz2`, `.lzma`, or `.zst`, the last decoded by the `zstd` binary. | Past the limit, another compression, or a stream that does not decode → `DebFileException` (Read) |

## Index decoding

Implemented by `Packages.load()` and `Packages._stanzas()` in `repo/packages.py`, which `Sources`
inherits, through the decoders in `repo/compress.py`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Decompressed size | Decoding stops as soon as the output passes `MAX_INDICES_BYTES` (256 MiB), so a compression bomb is never inflated in full. | → `PackagesException` (Read) |
| Stream integrity | A compressed index decodes to its end-of-stream marker; truncated or corrupt data is refused. | → `PackagesException` (Read) |
| LZMA dictionary | An `.xz` or `.lzma` stream asking for a dictionary over 128 MiB is refused before it is allocated. | → `PackagesException` (Read) |
| Stream padding | Any run of NUL bytes between or after compressed streams is skipped. | — |
| Encoding | The decoded index is UTF-8, as Debian Policy 5.1 requires of control data. | → `PackagesException` (Read) |
| Stanza separation | A blank or whitespace-only line ends a stanza, as Debian Policy 5.1 allows. | — |
| Line ends | CRLF line ends are read as LF. | — |

## Index loading

Implemented by `Component.load()` in `repo/component.py`, called through `Repo.load()` with an
`IndexLoad` mode: `STRICT` for the `sync` source and shared-root claims, `WRITABLE` for `insert`,
`remove`, and `check --fix`, `READ_ONLY` for the rest.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Unlisted index file | A per-arch `Release`, `Packages*`, or `Sources*` file the root Release digest block does not list is absent, as apt reads it: never probed or read, even with `--skip-verify`. | — |
| Missing index | An arch whose root Release lists no `Packages*` file present in storage, or no `Sources*` file for `source`, is skipped; only the strict `sync` source refuses it. | Strict → `ComponentException` (Read) |
| Started index | `insert` starts a skipped binary arch's index with a fresh per-arch `Release`, written over any unlisted one and listed in the root Release; no other write touches an unlisted one. | — |
| Unreadable index | An index that exists but does not decode, passes the size cap, or holds a bad `Sources` stanza, or a per-arch Release storage fails to read, stops `insert`, `remove`, and `check --fix`, which would replace that index or delete what it lists. | → `ComponentException` (Read) |
| Index storage failure | Storage fails while reading an index that exists: a backend failure, not an unreadable index, so every mode stops, the skipping ones included. | → `StorageException` (Generic) |
| Skipped unreadable index | `list`, `dump`, `stats`, `check` without `--fix`, and the `sync` target, which plans from the source, skip an unreadable index with a warning naming its cause, such as a refused redirect. | Logged |
| Sources index | A mirrored `Sources` index is never written, so every non-strict load skips an unreadable one. | Logged |
| Index digest | A digest mismatch is never skipped; the `sync` target resets instead → [Index selection](#index-selection). | → `ChecksumException` (Distrustful) |

## Package stanzas

Parsed and written by `Package.parse()` and `Package.serialize()` through `debian.deb822`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Mandatory | `Package`, `Filename`, and `Size` are present. | → `PackageException` (Read) |
| Multi-line value | Continuation lines are kept, so a rewritten index carries `Description` and `Conffiles` unchanged. | — |
| Encoding | Values are written verbatim as UTF-8; no MIME encoding or rewrapping. | — |
| Single-line field | `Package`, `Filename`, `Size`, and every digest field hold no line break. | → `PackageException` (Read) |

## Release fields

Parsed by `Release.parse()` through the email parser and written by `Release.serialize()` through
`debian.deb822`; the hash blocks → [CRYPTO.md](CRYPTO.md#checksums).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Multi-line value | Continuation lines are kept, so a folded `Description` or a wrapped `Architectures` survives a rewrite. | — |
| Encoding | Values are written verbatim as UTF-8; no MIME encoding, date reformatting, or rewrapping. | — |
| Blank continuation | A continuation line of only spaces or tabs, which apt continues over but a deb822 reader ends the stanza at, is written as ` .`, the empty-line form. | — |

## Sources stanzas

Parsed by `Sources._expand_stanza()`. Each stanza names several payload files under one `Directory`;
every file becomes one record keyed by `<directory>/<name>`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Unreadable line | A stanza holds no line that would hide the fields after it → [Blank lines](#blank-lines). | → `PackagesException` (Read) |
| Directory | Present, not `.`, and passes the unsafe-key rule below. | → `PackagesException` (Read) |
| File name | A bare name: no `/` segment, and passes `is_safe_name()`; the joined key passes the unsafe-key rule. | → `PackagesException` (Read) |
| Size | Agrees across every hash block that lists the file. | → `PackagesException` (Read) |
| Digests | At least one algorithm normalization keeps; `Files` alone is MD5, which it drops → [CRYPTO.md](CRYPTO.md#checksums). | → `PackagesException` (Read) |
| Shared payload | A file named by several stanzas is kept once, last stanza wins; disagreeing digests are logged. | — |
| Mutation | `insert` is refused; `remove` drops nothing and logs how many source payloads it kept; `save` writes nothing. | `insert` → `PackagesException` (Read) |
| Container | The source architecture resolves to `Sources` on the read and the write path alike, through `container_for()` in `repo/component.py`: `Packages.setup` names its file from the layout, so a binary container would write a binary index into the canonical `Sources` path. | → `PackagesException` (Read) on the refused insert |
| Insert architecture | A package whose control field names the source architecture is refused before the transfer, as a `.changes` is when any of its `Architecture` tokens names it. | → `ActionException` (Generic) |

## Filename safety

Package metadata names storage objects, so a `Filename:` field copied from a source repo picks the
key a write lands on, and a root `Release` digest block names the index keys a mirror fetches. The
checks below constrain both; unsafe names fail before any storage mutation.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Unsafe key | txstore's `is_unsafe_path()`, shared by every caller below → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#filename-safety). | — |
| `Packages.remove()` | Matched package filename passes the unsafe-key rule. | → `PackagesException` (Read) |
| `RepoSync` index set | Release-listed index key and path pass the unsafe-key rule. | Entry dropped from the index set and logged |
| `Packages` index parse | Stanza `Filename`, POSIX-normalized, passes `is_safe_name()`: not empty, not `.`, and the unsafe-key rule. | Stanza dropped from the container and logged |
| Index tree | In a componented layout, a key is in the `dists/` tree when its first segment folds to `dists` under Unicode case folding, as `Dists/` or `diſts/`, since a case-insensitive storage writes it there. | — |
| Index tree contents | Every dist sharing the root keeps its Release and indices in the `dists/` tree. | — |
| `Packages` payload in the index tree | A stanza `Filename` in the index tree starts with the exact own `dists/<dist>/` and ends in `.deb`, `.udeb`, or `.ddeb` in any letter case, which no index, Release, signature, or `by-hash` object does. | Stanza refused and logged |
| Index tree without dist | A layout with no dist has no own tree. | — |
| Refused payload keep | The key of a refused stanza is never deleted by a sync, neither as a removal of the package diff nor as an orphan, nor as a corrupt payload `--verify-existing` finds when the source refuses it, nor purged by `check --fix`, while an index names it. | — |
| Refused source key | A source refusing a key its target accepts, as a dist synced under another name, leaves it out of the source package set. | — |
| Refused payload rewrite | A refused stanza is left out of an index a write rewrites, so its key is no longer kept once no index names it. | Its distinct keys counted and the first named in one warning |
| `Sources` directory in the index tree | A stanza `Directory` is not in the index tree; source file names fit no suffix rule. | → `PackagesException` (Read) |
| Unmirrorable index | A sync source index that holds stanzas, every one refused under `Packages` payload in the index tree or dropped as an unsafe path, mirrors none of the dist's payloads, as a dist synced under another name. | → `RepoSyncException` (Sync), before any transfer |
| Partly refused index | A sync source index with some kept stanzas syncs them; its unsafe stanzas are only logged. | — |
| Refused key report | The sync report counts the distinct refused keys of every source index the run last loaded, a key several archs name counted once, and the purged orphans of every pass. | — |
| Refused key report exclusion | A key kept only because a target index or an earlier pass's source refused it is not counted, since the next run purges it. | — |
| Package report | The sync report's added and removed packages, brief and JSON, are the index diff between the source the run last loaded and the target as the run found it, not copies or deletions; purged orphans and the target metrics count objects. | — |
| `Sources` payload | Stanza `Directory`, each listed file name, and the joined payload key → [Sources stanzas](#sources-stanzas). | → `PackagesException` (Read) |
| Insert `Package` name | The `.deb` control `Package` field is present and a Debian Policy name, `^[a-z0-9][a-z0-9+.-]+$`, checked before the transfer. | → `DebFileException` (Read) |
| Insert source name | The control `Source` field, a trailing ` (<version>)` stripped, else the `Package` field, is a Debian Policy name as above, checked before the transfer. | → `DebFileException` (Read) |
| Insert version | The control `Version` field is present and a Debian Policy version, `^(?:[0-9]+:)?[A-Za-z0-9][A-Za-z0-9.+~-]*$` not ending in `-`, checked before the transfer. | → `DebFileException` (Read) |
| Insert pool path | The Debian source pool key `pool/[<component>/]<prefix>/<source>/<upload file name>` from `pool_path()` in `repo/params.py` passes the unsafe-key rule, checked before the transfer. | → `DebFileException` (Read) |
| Insert pool object | A pool key the target already holds is replaced only by identical bytes: every dist of the root and every arch index may list it, and their records name the bytes it holds. An identical upload passes. | Different bytes → `ActionException` (Generic), the staged transfer discarded |
| Insert pool prefix | `lib` and the next letter for a source name longer than 3 starting with `lib`, else its first letter. | — |
| `.changes` file list | Every `Checksums-Sha256` entry is a bare file name: no `/` segment, and it passes `is_safe_name()`. | → `ChangesException` (Read) |
| Storage paths | Confinement, reserved names, and footmark reclaim → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#filename-safety). | → `StorageException` (Generic) |

## Control file encoding

Implemented by `DebFile.get_package()`, `Changes.parse()`, and `Release.parse()`. Debian Policy 5.1
requires UTF-8 control data; indices → [Index decoding](#index-decoding).

| Rule | Constraint | Failure |
| -- | -- | -- |
| `.deb` control file | UTF-8, checked before the transfer. | → `DebFileException` (Read) |
| `.changes` file | UTF-8; a clearsigned one is checked on its signed body. | → `ChangesException` (Read) |
| `Release` | UTF-8, else read as latin-1, as some repositories publish it; an `InRelease` body is decoded the same way. | — |

## Repeated fields

Implemented by `Changes.parse()`, `Release.parse()`, and the `Sources` stanza expansion;
`Package.parse()` reads stanzas through `debian.deb822`, which keeps the last value.

| Rule | Constraint | Failure |
| -- | -- | -- |
| `.changes` | No field appears twice, names compared without case, as dpkg refuses one: its digests and architectures gate the insert. | → `ChangesException` (Read) |
| `Release` and `Sources` | A repeated field keeps its last value, so a sloppy mirror still syncs. | — |

## Blank lines

Implemented by `parse_stanza()` in `repo/stanza.py`, called by `Changes.parse()`, `Release.parse()`,
and `Sources._expand_stanza()`. Debian Policy 5.1 ends a paragraph at an empty line; a `.changes`
and a `Release` hold one, and a `Sources` index is split into stanzas first.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Line ends | CRLF is read as LF. | — |
| Leading and trailing empty lines | Ignored. | — |
| Whitespace line | A line of only spaces or tabs continues the field before it, as apt reads it. | — |
| Unreadable line | A line that is neither a field, a continuation, nor empty, such as one with no colon, a space before the colon, or a bare CR, would end the fields and hide the rest. A `Release` is checked after its unindented-continuation repair. | `.changes` → `ChangesException` (Read); `Release` → `ReleaseReadException` (Read); `Sources` stanza → `PackagesException` (Read) |
| `.changes` | One paragraph: no empty line between two fields, as its digests and architectures gate the insert. | → `ChangesException` (Read) |
| `Release` | The first paragraph is read, as apt reads it, so freshness and the index set agree with its clients; a later one is ignored. | Logged as a warning |

## Log levels

Flag and variable → [CONFIG.md](CONFIG.md#global-flags).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Accepted values | `CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`; case-insensitive. | Other → usage error (Usage) |

## History retention

Implemented by `positive_int_type()` and `history_max_age_type()` in `argtypes.py`; flags →
[CONFIG.md](CONFIG.md#global-flags).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Integer | Plain ASCII decimal, optional sign, surrounding whitespace ignored; `1_0` and non-ASCII digits are refused. | → `ArgumentTypeError` (Usage) |
| `--history-keep` | 1 or greater. | Below 1 → `ArgumentTypeError` (Usage) |
| `--history-max-age` | 0 to 36500 days, txstore's bound; meaning of `0` → [CONFIG.md](CONFIG.md#global-flags). | Outside → `ArgumentTypeError` (Usage) |

## Deletion limit

Implemented by `percent_type()` in `argtypes.py`; flag → [CONFIG.md](CONFIG.md#sync), rule →
[Index selection](#index-selection).

| Rule | Constraint | Failure |
| -- | -- | -- |
| `--max-delete-percent` | An [integer](#history-retention) from 0 to 100. | Outside → `ArgumentTypeError` (Usage) |

## Environment values

Implemented by `_env.py` and `_options.py`; resolution → [CONFIG.md](CONFIG.md#resolution).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Switch true | `1`, `true`, `yes`, `on`; case-insensitive, surrounding whitespace ignored. | — |
| Switch false | `0`, `false`, `no`, `off`; case-insensitive, surrounding whitespace ignored. | — |
| Switch other | Never read as true, so a typo cannot disable verification. | → usage error naming the variable (Usage) |
| Valued | Converted and checked as the flag's value would be. | → usage error naming the variable (Usage) |
| Prefix | Only `DEBKIT_` names are read; another name is a programming error. | Other name → uncaught `ValueError` |

## Release dates

Implemented by `parse_release_date()` and `Release.date()` in `repo/release.py` for the root Release
`Date` and `Valid-Until` fields. Both raise `ValueError`, which never reaches the CLI: the freshness
check maps it → [CRYPTO.md](CRYPTO.md#release-freshness).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Format | RFC 2822 date as `email.utils.parsedate_to_datetime` reads it, e.g. `Sat, 10 Jun 2023 08:47:46 UTC`. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Tokens | A leading weekday, a token ending in `,` or a weekday name, is dropped; exactly day, month, year, time, and zone remain. Any other count is refused, so a named zone cannot hide before an accepted last token. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Zone | Last token `UTC`, `GMT`, `UT`, `Z`, or a numeric `+hhmm` / `-hhmm` offset; `-0000` is read as UTC. A named zone such as `CEST`, a missing zone, or trailing text is refused, since it would otherwise read silently as UTC. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |

## Package pattern matching

Implemented by `pkg_pattern_type()` in `argtypes.py` for `--pkg-pattern` and `DEBKIT_PKG_PATTERN`,
before the target is read; `Packages.remove()` matches the compiled patterns; flag →
[CONFIG.md](CONFIG.md#remove).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Shape | Non-empty JSON object mapping package field names to regex strings; any field, no allow-list. | Invalid JSON, another JSON type, `{}`, or a non-string value → `ArgumentTypeError` (Usage) |
| Match | Every supplied field pattern matches, using `re.search` without anchoring. | — |
| Length | At most 500 characters per pattern; checked before compilation. | Longer → `ArgumentTypeError` (Usage) |
| Backtracking | Patterns are trusted operator input and are not checked for catastrophic backtracking; anyone who sets the pattern can already remove every package. | — |
| Compiles | Every pattern compiles with `re.compile`. | `re.error` → `ArgumentTypeError` (Usage) |

## Architectures

Used by `ActionSync` and `insert`; flag → [CONFIG.md](CONFIG.md#sync). The token rule is
`is_valid_arch()` in `repo/params.py`: a token names the `binary-<arch>/` directory of a storage
path.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Value | Comma-separated string; split on commas, with no trimming or case folding; default → [CONFIG.md](CONFIG.md#sync). | — |
| Empty token | Dropped, so `amd64,,arm64` selects two architectures; a value of commas alone selects none, and the Release tokens decide. | — |
| Empty string | No override is applied. | — |
| Token | At most `ARCH_MAX` (64) lower-case letters, digits, and `-`, not starting with `-`, e.g. `amd64`, `hurd-i386`; a flag token is checked before any storage is opened. | Flag token → `ActionException` (Generic) |
| Release token | A root Release `Architectures` or `Architecture` token follows the token rule. | Dropped and logged |
| Per-arch Release | A component's `binary-<arch>/Release` or `source/Release` reads `Architecture` first, as Debian writes it there, and `Architectures` only when `Architecture` is absent; the slot's arch or `all` is listed. | Neither field → `ComponentException` (Read); mismatch → `ComponentException` (Read) |
| No Release token | A root Release with neither `Architectures` nor a valid `Architecture` token selects the empty arch in a flat repo; a componented one selects each arch its digest block lists `<component>/binary-<arch>/Packages*` for, under the token rule, `all` skipped. | Bad token dropped and logged |
| No architecture | A strict load, the `sync` source, that selects no architecture loads nothing, so a sync would purge the target. | → `RepoReadException` (Read) |
| Upload token | Every `.changes` `Architecture` token and the `.deb` control `Architecture` follow the token rule, checked before the transfer. | → `ActionException` (Generic) |
| Index slot | `Component.insert_pkg` refuses an arch that is neither empty nor a token, whatever its caller checked. | → `ComponentException` (Read) |
| Insert target | A `.deb` goes to its control `Architecture` alone; an `all` or missing one goes to every root Release architecture but `source`. The `.changes` field and its file order play no part. | — |
| No binary target | An `all` or arch-less `.deb` while the root Release lists no architecture but `source`, refused before its transfer. | → `ActionException` (Generic) |
| `source` | Selects the source pseudo-architecture: `<component>/source/Sources*` is parsed and every payload it lists joins the package set. The index is mirrored, never regenerated. | — |

## S3 canned ACLs

Implemented by `object_acl_type()` and `bucket_acl_type()` in `argtypes.py` over txstore's
`parse_object_acl()` and `parse_bucket_acl()`; values →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.5/VALIDATION.md#s3-canned-acls).

| Rule | Constraint | Failure |
| -- | -- | -- |
| `--s3-default-acl` | An object canned ACL, or `none` to send no ACL. | Other → `ArgumentTypeError` (Usage) |
| `--s3-bucket-acl` | A bucket canned ACL. | Other → `ArgumentTypeError` (Usage) |

## Maintenance

Add the rule here with its failure notation, add success and failure tests per
[TESTING.md](TESTING.md#required-coverage), and add a new class to
[EXCEPTIONS.md](EXCEPTIONS.md#domain-exceptions) when one is introduced. A rule txstore owns is
linked, never restated.
