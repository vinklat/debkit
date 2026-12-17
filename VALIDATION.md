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
| Names | A componented source's dist and every component pass `is_safe_name()`: non-empty, no `.` segment, and the [unsafe-key rule](#filename-safety); `/` is allowed, as in `updates/main`. A `.` segment is refused, not normalized: `bookworm/./x` would alias `bookworm/x`, and `bookworm/main/binary-amd64/.` would hide an index directory dist. A flat dist names a directory only when it is a real dist. | → `RepoParamsException` (Generic) |
| Index directory dist | A componented dist of three or more `/` segments whose last is an index directory, `binary-<arch>` or `source`, as `bookworm/main/binary-amd64`: its root Release key would read as a component's → [Index selection](#index-selection). | → `RepoParamsException` (Generic) |
| Sync dist | A sync's target names the source's tree in the source's layout, flat or componented, since a sync deletes only what the target's own indices named: both place the root `Release` on one key, so rootless flat spellings, as `./` and `/`, are one tree. Checked before any storage opens, so no target path is created. | → `ActionException` (Generic) |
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
| Release-owned key | `RepoParams.owned_release_key()` maps a stanza path to a Release key only when it carries the layout prefix, `dists/<dist>/` or the flat directory, or the layout has none: a path outside it, as a root `pool/x.deb`, is never owned or verified by a Release block listing the same text, which names the dist's own file → [Index selection](#index-selection) |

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
| Unpublished entry | A selected path the source does not publish stays in the set, so it is never deleted from the target | — |
| Sync deletion | A sync deletes only a held key the target's Release or indices named before the pass and no source index, payload, or refused key names now, so it never judges a key its own dist did not name; `deletion_candidates()` in `repo/repo_sync.py` is the one rule | — |
| Own index key | A key under the own `dists/<dist>/` that is no own-tree payload belongs to the own dist alone, since a nested dist is refused first: no source refused key keeps it from a sync, and no other dist's claim keeps it from a sync or `check --fix`; the own index's refused key still keeps it from `check --fix` → [Filename safety](#filename-safety). A directory under the own tree with no root Release is no dist, so a listed index key there is the own dist's, until a Release landing there makes the root refused under the nested dists row; `is_own_index_key()` in `repo/params.py` | — |
| Target named keys | Every safe key the target's root Release lists, whatever this run selects, and every payload its loaded indices name; also the layout path of each of `Release`, `InRelease`, and `Release.gpg`, found or not, so an unpaired `Release.gpg` its load skipped goes unless the source pairs it; `Repo.listed_named_keys()` | — |
| Unloaded target named keys | A target unloaded after a checksum failure still names its root Release files and every safe key that Release lists, so a sync deletes a root form or an index the source dropped; no index of it loaded, so its payloads are left to `check --fix`; `RepoRW.unload()` | — |
| Narrowed selection | An index a narrowed selection or exclude glob drops is deleted by the next sync; a payload only an index that no longer loads names is left to `check --fix` → [CONFIG.md](CONFIG.md#check) | — |
| Unnamed object | A held key no target index named, as an orphan an older release or a failed run left, is never deleted by a sync; `check --fix` purges it | — |
| No deletion | `--indices-only` and a target storage that cannot list plan no deletion. Such a run copies the source's Release, so an index the source dropped is then named by no target index: no later sync deletes it, and `check --fix` purges it → [CONFIG.md](CONFIG.md#check) | — |
| Payload deletion | A payload dropped from one source index stays while another selected source index lists it, so a shared `all` payload survives its removal from one architecture | — |
| Shared root | A componented root may hold other dists beside the own one, sharing `pool/`: a sync, `check --fix`, or `remove` never deletes a path under another `dists/<dist>/`; another dist's claim never keeps an [own index key](#index-selection) | — |
| Shared root dists | Each other dist is named by its `dists/<dist>/Release` or `InRelease` key, so a name may hold `/`, as MongoDB's `bookworm/mongodb-org/8.0`; a name reading as an index directory is a component's Release → [Debian source strings](#debian-source-strings) | — |
| Nested dist Release | A listed `Release` or `InRelease` below the own tree whose directory is no index directory, as `main/InRelease`, would name a dist nested in the own one, so it is dropped, logged, and never mirrored nor deleted; `RepoParams.names_nested_dist()` | — |
| Nested dists | No dist's name is a `/`-segment prefix of another's: each would write and delete in the other's tree. `RepoRW.checked_listing()` guards a sync, `remove`, `check`, and an `insert` that creates its dist before any claim is read: a listing names every dist, and `shared_root()` takes only the listing it returned | → `RepoReadException` (Read), before any write |
| Nested dist probes | An `insert`, and a `remove` or sync whose target cannot list, probe the root Release of each dist that would nest with the own dist or the components they write; `RepoRW.probe_nested_dists()`. A probe finds no dist below a component they do not write, as `bookworm/contrib/x`: an `insert` into a dist the target holds writes nothing in that tree, and the next run that lists refuses the root under the nested dists row | → `RepoReadException` (Read), before any write |
| Nested dist creation | A componented `insert` that creates its dist also lists the root when the target can: no probe names a dist below a head the insert does not write, as `bookworm/mongodb-org/8.0` below a new `bookworm`; a flat layout has no `dists/` tree and never lists | → `RepoReadException` (Read), before any write |
| Unlisted check | A `check` whose target cannot list reads no other dist's claim and deletes nothing, so it probes no dist and passes on a nested root | — |
| Shared root payload | A sync, `check --fix`, or `remove` never deletes a payload another dist's index lists or refuses, except a corrupt one under the corrupt-payload row | — |
| Withheld deletion | A sync deletion another dist may claim is kept, counted in the report | — |
| Shared root payload key | A source payload key lands under `dists/` only as a binary package of the own tree → [Filename safety](#filename-safety) | — |
| Shared root payload replace | A sync overwrites a held payload whose stored digests differ from the source only when every index of every other dist that lists it records the source's bytes with a SHA digest; skipping the copy would leave the own Release naming bytes the target lacks | Another dist records other bytes, no SHA digest, or did not load → `RepoSyncException` (Sync), before any transfer |
| Shared root held bytes | A held payload the replace rule refuses is read back first: bytes that are already the source's have their digests recorded and are kept without a copy, so a neighbour that does not load blocks only a real change | — |
| Shared root corrupt payload | `check --fix` deletes a payload whose bytes fail the own indices unless a record of it in any index of another dist matches those bytes or carries no SHA digest, which cannot tell; bytes no index records serve no dist, so a later sync or insert places the payload again | — |
| Shared root claims | Each other dist loads exactly the binary and source indices its root Release lists, without signature or digest checks, since its claims and the digests each of its indices records only keep paths; a flat layout reads no claims, though it still refuses every `dists/` key → [Filename safety](#filename-safety), [known deviation](ROADMAP.md#known-deviations) | — |
| Shared root components | An index key claims with its head before `binary-<arch>/` or `source/` as the component, so a component may hold `/`, as `updates/main`; the `Components` field is not read | — |
| Shared root unselected heads | Every listed head of another dist claims, selected or not | — |
| Shared root unknown | Another dist whose name is not safe, or whose Release or a listed index does not load or is missing, leaves its payloads unknown; so does a `dists/` path under no dist's root Release, and a storage that cannot list | → only keys of the own `dists/<dist>/` that are no binary package are deleted, and no held payload is overwritten; logged as a warning |
| Absent entry | A selected path the target lacks and no parse proved is copied by a forced pass without a source probe, even when both root Releases record its digest alike: the last sync copies the Release whether or not it copied the object | Missing at the source → skipped at transfer, logged at debug, never retried |
| Absent entry recovery | An absent entry never forces the index pass, so a run with nothing else to sync copies nothing; one the source 404ed once is recovered by the next forced pass or `--indices-only` | — |
| Parse-proven entry | A selected path a load found at the source (a root Release file, a component `Packages` or `Sources` form, or the per-arch `Release` beside it) is copied without a source probe when the target lacks it: the load already found it there → [Index loading](#index-loading) | A source that stops publishing it fails the transfer → `RepoSyncException` (Sync) |
| Held entry | A selected path the target already holds is transferred without a source probe: an earlier transfer proved the source publishes it, so a changed digest is a republish. Digests both root Releases record alike settle it without a digest round trip | A source that stops publishing it fails the transfer → `RepoSyncException` (Sync) |
| Unloaded target | A target whose Release did not load, empty or unloaded after a checksum failure, settles no entry: agreement and stored metadata are both skipped, so every selected path it holds is copied again | — |
| Unreadable target index | A target index skipped as unreadable forces the index pass even when both root Releases are the same bytes: the plan compares the loaded packages, never the Release hashes alone → [Index loading](#index-loading) | — |
| Later pass | A pass after the source changed mid-sync reloads the target through the transaction first, so agreement compares against the Release the previous pass staged | — |
| Unsettled source | A source whose Release hash still differs after `MAX_UPDATED_REPO_RETRIES` (4) passes is not read again: the run commits the last pass, which matches the Release it loaded | Logged as a warning |
| Payload naming an index | A stanza `Filename` a Release digest block also lists is an index, not a payload: it leaves the package set, so the rules above alone decide whether it is copied or deleted and selection cannot disagree with the payload copy; in any layout a `Filename` that is the dist's root `Release`, `InRelease`, or `Release.gpg` path is a root form, never a payload, though no digest block lists it → [CRYPTO.md](CRYPTO.md#verification-order) | Dropped from the package set and logged |
| Own-tree payload role | A binary package of the own tree is a payload by its key: a Release-listed one leaves the index set and stays in the package set, so it is copied once → [Filename safety](#filename-safety) | Logged once with the count |
| Unnamed own-tree payload | A Release-listed binary package of the own tree that no loaded stanza names is no key the dist names: it is never copied, a sync deletes it where the target named it, and `check` reports it as an orphan, so an old mirror holds what a fresh one does | — |

## Deletion limit

Implemented by `DeletionBudget` in `repo/repo_sync.py`; the flag → [CONFIG.md](CONFIG.md#sync).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Purpose | Keeps a misread or truncated source from purging the target in one run; each run counts a fresh base, so it does not bound a signed source that drops objects over several runs. | — |
| Value | `--max-delete-percent`, an integer `0..100`, parsed by `percent_type()` in `argtypes.py`. | → `ArgumentTypeError` (Usage) |
| Base | The held keys the target named before the run's first deleting pass → [Index selection](#index-selection), counted once. | — |
| Share | The deletions of every pass of one run, summed, are at most the value's share of the base. | → `DeletionLimitException` (Sync), before the pass deletes or copies; noted with the flag and its variable |
| No limit | `100` sets no limit and never counts the base. | Logged once as a warning |
| Root forms | A root `Release`, `InRelease`, or `Release.gpg` a sync deletes goes because the source's root Release replaces it, so it is outside the share and the base: a target holding only a stale `Release.gpg` loses it in one run. | — |
| Scope | A sync only; `check --fix` and `remove` set no limit → [ROADMAP.md](ROADMAP.md#features). | — |
| Verify removal | A corrupt payload `--verify-existing` deletes before the first pass is a repair, not a planned deletion: it is outside the share and the report's deleted count, and the base is counted after it → [CRYPTO.md](CRYPTO.md#verification-failures), [ROADMAP.md](ROADMAP.md#internal-design). | — |

## Index exclude globs

| Rule | Constraint | Failure |
| -- | -- | -- |
| Value | Comma-separated `fnmatch` globs; the empty string excludes nothing | — |
| Empty token | Dropped, so `a,,b` excludes two globs | — |
| Match target | The path as the root Release lists it, relative to the layout prefix | — |
| Matching | Case-sensitive; `*` crosses `/` | — |
| Scope | Every candidate index, discovered while parsing as well as listed in the Release; the root `Release`, `Release.gpg`, and `InRelease` are never filtered | — |
| Effect | An excluded index is not mirrored; a sync deletes a held copy the target's Release listed, and `check --fix` purges any other as an orphan | — |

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
| Index digest | A digest mismatch is never skipped; the `sync` target is unloaded instead → [Index selection](#index-selection). | → `ChecksumException` (Distrustful) |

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
| `Packages.remove()` | Matched package filename passes `is_safe_name()`: no `.` segment, and the unsafe-key rule. | → `PackagesException` (Read) |
| `RepoSync` index set | A Release-listed index key passes `is_safe_name()`: no `.` segment, which would alias a held index the sync then deletes, and the unsafe-key rule; its path passes the unsafe-key rule. | Entry dropped from the index set and logged |
| `Packages` index parse | Stanza `Filename`, POSIX-normalized, passes `is_safe_name()`: not empty, no `.` segment, and the unsafe-key rule. | Stanza dropped from the container and logged |
| Index tree | In any layout, a key whose first segment case-folds to `dists` lies in the index tree, where every componented dist sharing the root keeps its Release and indices; a flat layout owns no tree there, a flat dist named `dists` included; `RepoParams.in_index_tree()`. | — |
| Own-tree payload | A stanza `Filename` in the index tree is a payload only under the exact own `dists/<dist>/`, which a flat layout lacks, and ending `.deb`, `.udeb`, or `.ddeb` in any letter case, as Docker, MongoDB, and Proxmox place them; no index, Release, signature, or `by-hash` key ends so. `RepoParams.refuses_payload_key()`. | `Packages`: stanza refused, its key kept, logged → refused key |
| Root payload key | In a componented layout a stanza `Filename` outside the index tree is a payload wherever it lies, `pool/` or not, since Debian reads it relative to the archive root: it may overwrite a held object no dist records, and a later sync deletes it only once an old target index named it; no Release block owns it, whatever the Release lists → [Index selection](#index-selection). | — |
| Refused key | A refused key is never copied or deleted as a payload, and never an orphan of `check --fix`, since another dist's tree may hold it; another dist's refused key claims like a listed payload, but never an [own index key](#index-selection). | — |
| Refused own index | A refused key the dist's own Release lists stays an index, since no other dist's tree holds it: a selected one is copied as an index, and a sync deletes it once the source's Release no longer lists it, a source stanza refusing it or not → [Index selection](#index-selection). | — |
| Refused key rewrite | An `insert` or `remove` rewriting an index leaves its refused stanzas out, so no index then names their keys. | Logged once as a warning naming the count and the first keys |
| Unmirrorable index | A source index whose every stanza was refused or unsafe names another dist's payloads, as a source fetched under an alias of its dist whose indices name another `dists/<dist>/` tree. Only stanzas the parse refuses count: one dropped later as a root form or a Release-owned key leaves an index that reads as emptied, whose deletions the [deletion limit](#deletion-limit) bounds. | → `RepoSyncException` (Sync), before any transfer |
| `Sources` index tree | A `Sources` `Directory` is never in the index tree: source file names fit no suffix rule. | → `PackagesException` (Read) |
| `Sources` payload | Stanza `Directory`, each listed file name, and the joined payload key → [Sources stanzas](#sources-stanzas). | → `PackagesException` (Read) |
| Insert `Package` name | The `.deb` control `Package` field is present and a Debian Policy name, `^[a-z0-9][a-z0-9+.-]+$`, checked before the transfer. | → `DebFileException` (Read) |
| Insert source name | The control `Source` field, a trailing ` (<version>)` stripped, else the `Package` field, is a Debian Policy name as above, checked before the transfer. | → `DebFileException` (Read) |
| Insert version | The control `Version` field is present and a Debian Policy version, `^(?:[0-9]+:)?[A-Za-z0-9][A-Za-z0-9.+~-]*$` not ending in `-`, checked before the transfer. | → `DebFileException` (Read) |
| Insert pool path | The Debian source pool key `pool/[<component>/]<prefix>/<source>/<upload file name>` from `pool_path()` in `repo/params.py` passes `is_safe_name()`: no `.` segment, and the unsafe-key rule; checked before the transfer. | → `DebFileException` (Read) |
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
| No architecture | A strict load, the `sync` source, that selects no architecture loads nothing, so a sync would delete every object the target's indices named. | → `RepoReadException` (Read) |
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
