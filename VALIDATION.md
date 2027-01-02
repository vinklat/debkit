# Validation contract

Owns: input constraints at the CLI, environment, storage-URL, and `RepoParams` boundaries,
path-safety rules, the sync index selection, including which selected entries a sync copies, skips,
or recopies, and which held paths it deletes, and the purge scope of a check. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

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
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#storage-urls),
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
| Entry | Validated and matched by txstore → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#redirect-allow-list-entries) | Entry txstore refuses → `ArgumentTypeError` (Usage) with txstore's message |

## Debian source strings

Implemented by `RepoParams.from_deb_source()` in `repo/params.py`. Format is
`<url> <dist> [<component> ...]`; repeated whitespace is collapsed and surrounding whitespace is
stripped before parsing.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Field count | At least two fields. | → `RepoParamsException` (Generic) |
| Space in credentials | No field after the URL holds `@`: a raw space in the URL's credentials would make the rest of them a dist or component. `split_deb_source()` checks it, for the history commands too; the message names no field → [CONFIG.md](CONFIG.md#secrets). | → `RepoParamsException` (Generic) |
| Query | The URL field holds no `?`, even an empty query: a raw space in one would make the rest of it a dist or component. `split_deb_source()` checks it before any field is logged; the message names no field → [CONFIG.md](CONFIG.md#secrets). | → `RepoParamsException` (Generic) |
| Flat repository | Two fields: `url`, `dist`; no components; `is_flat=True`; `indices_prefix=""`. | — |
| Componented repository | Three or more fields: `url`, `dist`, components; `indices_prefix="dists/<dist>"`. | — |
| Input type | A string. | Non-string → `RepoParamsException` (Generic) |
| Names | A componented source's dist and every component pass `is_safe_name()`: non-empty, not `.`, and the [unsafe-key rule](#filename-safety); `/` is allowed, as in `updates/main`. A flat dist names a directory only when it is a real dist. | → `RepoParamsException` (Generic) |
| Sync dist | `_refuse_other_dist()` in `action/action_sync.py`: the `sync` source and target place their root `Release` at the same path, since every object keeps its source path; the URLs and components may differ. | Different path → `ActionException` (Generic), before any storage is opened |
| `--component` | `component_type()` in `argtypes.py` applies the "Names" rule and also refuses whitespace, which the root Release `Components` field it is written to cannot hold, and `@`, which no deb source can name. | → `ArgumentTypeError` (Usage) |
| Release `Components` token | A root Release token follows the "Names" rule, then the [index directory and depth token rules](#index-selection). | Dropped and logged |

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
| Compression preference | `Packages` and `Sources` discovery follows the codec order in `repo/compress.py`, the uncompressed index last |
| Index forms on save | A `Packages` save rewrites every form discovery found; one starting an index writes `Packages` and `Packages.gz`. |
| Uncompressed form not held | A save of a loaded `Packages` index refreshes the Release entry of an uncompressed index the Release lists and storage does not hold, without writing the file. |
| Form not rewritten | A `Packages` save unlists every other form of the index, as `Packages.zst`, and leaves its file in storage. |
| Package named like a form | In every layout, a key that starts like a form of an index and ends like a binary package under the payload file name row, as `Packages.foo_1_amd64.deb`, is no form of it → [Filename safety](#filename-safety). |
| Diff index | `Packages.diff/Index` is not a form of `Packages`, so a save keeps its Release entry. |
| Release files | Root `Release`, `Release.gpg`, and `InRelease`, and the per-component `Release` under the architecture directory (`binary-<arch>/` or `source/`), come from `indices_path()`, read and write alike |
| Component Release | Only a componented repo reads or writes a per-component `Release`; its component and architecture are non-empty; an empty one is a programming error, an uncaught `ValueError`. |
| Flat component | A flat layout has one component slot: the first `Components` token kept by the [Release `Components` token](#debian-source-strings) and [index selection](#index-selection) token rules, `/` when none is kept; further tokens are dropped, logged as a warning. Insert joins it whatever `--component` says. |
| Missing Components field | A componented repository whose source string names no components and whose root Release has no `Components` field selects the flat slot `/`, logged as a warning; components the source string names read no field and log nothing. |
| Flat Components field | A new flat repository is set up without `Components`; a save never rewrites the field, so a loaded one is kept. |
| Componented Components field | A save keeps every token the loaded field lists, in order, even one the load did not select or dropped, and appends each component the source string names or `insert` adds to that the field does not list, even one with no index. |
| Architectures field | A save keeps every token of `Architectures`, or without that field of an `Architecture` that keeps a token, and appends each loaded architecture it lacks, as one `insert` adds; never `source` or `all`. |
| Missing or empty Architectures field | A save adds no missing `Architectures` and leaves an empty one empty: apt then reads every listed index, and a first token would hide the others. |
| Flat pool key | `--component` still names the pool key of a flat insert → [Filename safety](#filename-safety). |
| Flat index | Every arch slot of a flat component shares one `Packages` container, and one `Sources` container, since the layout names one file whatever the arch; it is saved once. |
| Flat index report | `stats` and `dump` report a flat arch slot as its arch and `all` packages, as a componented `binary-<arch>/` index lists them. |
| Flat arch-less package | A package with no `Architecture` is in every flat arch slot. |
| Flat payload plan | A flat sync copies its one index whole, so the package diff and the payload plan read the whole index whatever `--architectures` selects. |
| Release key | `RepoParams.release_key()` inverts the layout prefix: it strips exactly what `indices_path()` prepends |

Every other index, `Contents`, `Translation`, dep11, and `Commands` among them, is reached through
its Release-listed path rather than a built one.

## Index selection

Implemented by `IndexSelection.selects()` in `repo/index_selection.py`;
`RootRelease.component_tokens()` applies the index directory and depth token rules to the
`Components` field. The sync index set is the Release-listed paths, filtered by these rules, by the
exclude globs below, and by the index key rules → [Filename safety](#filename-safety). Publication
is settled per entry by its transfer; the source is never probed.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Component | A key's component is the longest selected or nested component it starts with, followed by `/`, as `updates/main` | — |
| Nested component | A head before a listed `binary-<arch>/` or `source/` index, below a selected component, as `main/debug` below `main` | — |
| Nesting ignores `Components` | Nesting reads listed heads, not `Components`, so a nested component it leaves out still owns its keys | — |
| Heads never select | A head only moves a key out of the selection, never into it | — |
| Selection without a source string | The root Release `Components` tokens are the selected names, so a nested component one names is mirrored | — |
| Directory without indices | A directory no listed binary or source index sits directly below nests nothing; unless the selection names it, its keys stay under the component above it, as `main/i18n` keeps the translations of `main` | — |
| Listed index below a directory | A binary or source index the Release lists directly below `main/i18n` nests it like any head, whether or not the index exists | — |
| Nested directory orphans | Keys of a directory nested that way leave `main`, so a held copy falls under the stale index and sync orphans rows | — |
| Index directory component | A `Components` token with a `/` whose last segment is an index directory, `binary-<arch>` or `source`, as `main/binary-amd64`, is not a component, so it cannot claim a file the component above it loads | → dropped, logged as a warning |
| Index directory head | A listed head ending in an index directory nests its longest prefix not ending in one, when that prefix is below a selected component: `main/x/binary-amd64` nests `main/x`, `main/binary-amd64` nests nothing | — |
| Component depth | A `Components` token deeper than `MAX_COMPONENT_SEGMENTS` (8) `/` segments is not a component | → dropped, logged as a warning |
| Head depth | A listed head is cut to `MAX_COMPONENT_SEGMENTS` segments below the selected component it is under, before the index directory head rule, which never trims past that component | — |
| Cut head | A cut head owns the keys under it, so a selected component of any depth keeps its nested ones, and the names a key splits against stay within `MAX_COMPONENT_SEGMENTS` segments of the deepest selected component | — |
| Component selection | A key is selected only when its component is selected, so `main/debug` stays out of a source string selecting `main`; a key with a `/` under no selected or nested component is dropped | — |
| Selected index directory | A name the source string selects splits like any other, whatever its last segment, so selecting `main/source` beside `main` gives it `main/source/Sources*` | A strict load of it finds no index of its own → `ComponentException` (Read) |
| No component | A key with no `/`, or any key of a flat repository, belongs to no component, so the component rules pass it; which flat keys are indices → [Filename safety](#filename-safety) | — |
| Known architectures | The selected architectures plus every root Release token the Release token rule keeps but `all`, whatever `--architectures` selects, so an `all` token never leaves an index out → [Architectures](#architectures) | — |
| Known architecture of a listed index | An architecture the Release lists a `binary-<arch>/Packages*` index of a selected component for is known too, declared or not, under the same token rule, so its `Contents-<arch>` and dep11 files leave the set with that index | — |
| Architecture token | A `-<arch>` run ending at `.`, `/`, or the key end, matched only against the known architectures; where several end at one token the longest owns it | — |
| Unselected architecture directory | A key under a `binary-<name>/` directory is dropped unless `<name>` is a selected architecture or `all`, whether or not the Release declares it, since no load parses the index and a mirror would lack its payloads | — |
| `all` directory no load parses | A `binary-all/` index is mirrored even when no load parses it, without the packages only it lists: apt does not read it either, or only `source` is selected → [Architectures](#architectures) | — |
| Invalid architecture directory | A `binary-<name>/` directory whose `<name>` is empty or fails the token rule, as `binary-x86_64/`, can never be selected, so the unselected architecture directory row always drops it → [Architectures](#architectures) | — |
| Structural rule scope | The architecture-token, architecture-directory, source, and unparsed rules read the key below its component segment, so a component name such as `extra-armhf` or `installer-extras` never trips them | — |
| Source indices | A key under `<component>/source/`, a `Sources*` file name, or a `-source` token is selected only when `source` is a selected architecture | — |
| Unparsed index | A key under `debian-installer/` or an `installer-<arch>/` image tree whose `<arch>` is a known architecture, or one with a segment starting `Contents-udeb`, is dropped: nothing parses these, so a mirror would carry metadata for `.udeb` payloads it lacks | — |
| Unparsed index scope | The unparsed-index rule is structural, so an exclude glob cannot switch it off | — |
| Compression forms | Every compression of an index the Release lists is its own entry, uncompressed included; the rules above never prefer one form, so the mirror serves every form its signed Release names and its source serves intact | — |
| Unpublished entry | A selected path the source does not publish stays in the set; its deletion follows the sync deletion of a listed index row | — |
| Sync deletion | Except under the parsed and stale index rows, a sync deletes only a held path the target's own indices named and the source's do not: a payload of a loaded index, an index the target's root Release lists under the run's selection, or a root Release file | — |
| Sync deletion in a shared root | The shared root rows below limit the deletion of a payload, never of an index, which lies in the own `dists/<dist>/` or directly in the flat directory | — |
| Sync deletion of indices only | `--indices-only` deletes the same indices and root Release files as a full sync, and no payload | — |
| Sync deletion of an index a stanza named | A held path the source's root Release lists as an index is deleted only as one, so also with `--indices-only`, even when the target's `Packages` named it: the payload naming an index row decides which listed path is one | — |
| Sync deletion of a listed index | An index the source's root Release lists is never deleted, even when a head or architecture new in that Release takes it out of the selection, except under the parsed and stale index rows | — |
| Sync deletion of a parsed index | An index the target load parsed, the source load did not, and the run does not select, as one of a component only the target URL names, is deleted even when the source's root Release lists it, since a full sync deletes the payloads only that index names | — |
| Sync deletion of parsed index forms | Such a parsed index is deleted in every form either root Release lists, excluded or not: the sync copies the source's Release, and a load ignores the globs → [Index exclude globs](#index-exclude-globs) | — |
| Sync deletion beside a parsed index | The per-arch `Release` the target load parsed beside such an index, and every listed file named after it, as `Release.gpg`, goes with that index; alone, it is no parsed index | — |
| Sync deletion of a stale index | A held index the run does not select is deleted when its bytes do not match the digests the source's root Release lists for it: the sync copies the new Release and not the index, so every load that reads it would fail → [Index loading](#index-loading) | — |
| Stale index check | The held bytes are read only when the target's root Release records no SHA digest matching the source's for the index; one with a match is kept unread | — |
| Stale index check under `--skip-verify` | The check runs there too, since a later load without the flag, and apt, still verify the digest | — |
| Stale index without a SHA digest | An index the source lists without a SHA digest matches no held bytes, so a held copy the run does not select is deleted unread, even when current → [CRYPTO.md](CRYPTO.md#checksums) | — |
| Parsed or stale index with an unsafe key | A key the `RepoSync` index set row refuses names no parsed index form and no stale index, so a held file at its path is kept → [Filename safety](#filename-safety) | — |
| Sync orphans | A sync keeps every other held path: one no index names, or one named only by an index that is outside the selection, was skipped as unreadable, or belongs to a target that did not load; which of them `check --fix` purges → [Purge scope](#purge-scope) | — |
| Skipped payload deletion | A dropped payload a sync does not delete, under `--indices-only` or the shared root unknown row, stays: the new indices no longer name it, so no later sync deletes it; whether a check does → [Purge scope](#purge-scope) | — |
| Skipped payload replacement | A held payload the source changed under the same path keeps its old bytes under `--indices-only`, and the copied indices already record the new digests, so later syncs follow the held payload of another size and held payload of the same size rows | — |
| Payload shared by indices | Under the sync deletion row, a payload dropped from one source index stays while another selected one lists it, as an `all` payload removed from one architecture | — |
| Payload an unselected index lists | In a componented layout, a dropped payload also stays while it is listed by a held binary or source index that the run does not select, the source's root Release lists, and the sync does not delete | — |
| Payload an unselected index kept | A payload kept under the payload an unselected index lists row falls under the sync orphans row in every later sync whose target load parses no index that lists it | — |
| Deletion of a kept payload | Once a target load parses an index that lists it, it is a payload like any other: dropped when no index the source load parsed lists it, as after the source removed it there or when only the target URL names that index's component | — |
| Unselected index read | A sync reads such an index, unless its loads already parsed it, only when it would otherwise delete a held payload, by the source's root Release and without digest checks, since the index only keeps payloads | One that does not load keeps none, logged as a warning → [Index loading](#index-loading) |
| Remove payload deletion | In a componented layout, `remove` deletes the payload of a dropped stanza only when no binary or source index of the own dist that the Release lists and storage holds still lists it, whether or not the source string or `Architectures` selects that index | — |
| Remove payload entry | `remove` drops the entry the root `Release` holds for a payload it deletes; that of a payload it keeps stays | — |
| Remove unselected index | In a componented layout, `remove` reads an index its load left out or skipped only when no loaded index still lists a dropped payload, even one another dist then keeps | One that does not load stops `remove` before any delete → [Index loading](#index-loading) |
| Remove without a listing | In a componented layout on a storage that cannot list, `remove` treats every listed index its load left out or skipped as held, so an absent one stops it too | As a strict load → [Index loading](#index-loading) |
| Remove unselected index write | `remove` never writes an index its load left out or skipped | — |
| Remove in a flat layout | `remove` consults only the indices it loaded; one its load left out or skipped, as an undeclared `Sources`, keeps no payload and never stops it | — |
| Shared root | A componented root may hold other dists beside the own one, sharing `pool/`: a sync, `check --fix`, or `remove` never deletes a path under another `dists/<dist>/` | — |
| Shared root payload | A sync, `check --fix`, or `remove` never deletes a payload another dist's index lists, except a corrupt one under the corrupt-payload row | — |
| Shared root payload key | No source payload key lands under `dists/` except an own-tree payload → [Filename safety](#filename-safety) | — |
| Shared root payload replace | A sync overwrites a held payload whose stored digests or size differ from the source only when every index of every other dist that lists it agrees by a SHA digest with every source record that may verify it and carries one → [CRYPTO.md](CRYPTO.md#verification-order) | Another dist records other bytes, shares no SHA digest, as when no source record carries one, or did not load → `RepoSyncException` (Sync), before any transfer; skipping the copy would leave the own Release naming bytes the target lacks |
| Shared root held bytes | A held payload the replace rule refuses is read back first: bytes that match any source record that may verify it have their digests recorded and are kept without a copy, so a neighbour that does not load blocks only a real change | — |
| Shared root corrupt payload | `check --fix` deletes a payload whose bytes fail the own indices unless a record of it in any index of another dist matches those bytes or carries no SHA digest, which cannot tell; bytes no index records serve no dist, so a later sync or insert places the payload again | — |
| Shared root claims | Each other dist loads exactly the binary and source indices its root Release lists, without signature or digest checks, since its claims and the digests each of its indices records only keep paths | — |
| Shared root flat layout | A flat layout has no `dists/` tree, so it neither follows the shared root rules nor claims a payload | — |
| Shared root invalid directory | An index another dist lists under an invalid architecture directory claims nothing while the target holds no file directly in that directory, since no sync can ever bring it; a held one must load like any other | — |
| Shared root components | An index key claims with its head before `binary-<arch>/` or `source/` as the component, so a component may hold `/`, as `updates/main`; the `Components` field is not read | — |
| Shared root unselected heads | Every listed head of another dist claims, selected or not | — |
| Shared root unknown | Another dist whose name is not safe, or whose Release or a listed index does not load or is missing, save under the invalid-directory row, leaves its payloads unknown; so does a storage that cannot list | → nothing outside the own `dists/<dist>/` is deleted, logged as a warning |
| Absent entry | A selected path the target lacks and no parse proved is copied by a forced pass without a source probe, even when both root Releases record its digest alike: the last sync copies the Release whether or not it copied the object | Missing at the source → skipped at transfer, logged at debug, never retried |
| Absent entry refused | Such an entry an `http://` or `https://` source answers with 403 or 410 at transfer is left out like a missing one | → skipped at transfer, logged as a warning, never retried |
| Absent entry not served intact | With digest verification on, such an entry any source serves with bytes that do not match its record or run past its recorded `Size` is left out too, whether or not another form of the index verified: apt cannot use it at the source either | → skipped at transfer, logged as a warning, never retried; the mismatching copy → [CRYPTO.md](CRYPTO.md#verification-failures) |
| Absent entry under `--skip-verify` | With digest verification off, the bytes of such an entry are copied as served → [CRYPTO.md](CRYPTO.md#verification-switches) | — |
| Absent entry, other failures | Any other storage error, as HTTP 429 or 503, an `s3://` refusal, or a transport error, does not say the source lacks the entry; a refused redirect → [STORAGE.md](STORAGE.md#storage-errors) | Retried, then → `RepoSyncException` (Sync) |
| Absent entry recovery | An absent entry never forces the index pass, so a run with nothing else to sync copies nothing; one a transfer skipped once is recovered by the next forced pass or `--indices-only` | — |
| Parse-proven entry | A selected path a load found at the source (a root Release file, a component `Packages` or `Sources` form, or the per-arch `Release` beside it) is copied without a source probe when the target lacks it: the load already found it there → [Index loading](#index-loading) | A source that stops publishing it, unless it is a root Release file, fails the transfer → `RepoSyncException` (Sync) |
| Held entry | A selected path the target already holds is transferred without a source probe: an earlier transfer proved the source publishes it, so a changed digest is a republish. Digests both root Releases record alike settle it without a digest round trip | A source that stops publishing it, unless it is a root Release file, fails the transfer → `RepoSyncException` (Sync) |
| Unloaded target | A target whose Release did not load, empty or reset after a checksum failure, settles no entry: agreement and stored metadata are both skipped, so every selected path it holds is copied again | — |
| Unreadable target index | A target index skipped as unreadable forces the index pass even when both root Releases are the same bytes: the plan compares the loaded packages, never the Release hashes alone → [Index loading](#index-loading) | — |
| Root Release file change | When nothing forces the index pass but the bytes of a root `Release`, `InRelease`, or `Release.gpg` differ, only the root files are copied: a new signature over the same content changes no index | — |
| Root Release file added | A root `Release`, `InRelease`, or `Release.gpg` the source publishes and the target lacks forces the index pass | — |
| Root Release file listed | A root `Release`, `InRelease`, or `Release.gpg` a digest block names is no listed index: only whether the source load found the file decides its copy and deletion | — |
| Root Release file dropped | A root `Release`, `InRelease`, or `Release.gpg` the source does not publish is deleted from the target, whether or not the target load found it, since apt prefers a stale `InRelease` to a new `Release`; one the source load read as missing because it was refused counts as not published → [CRYPTO.md](CRYPTO.md#gpg) | — |
| Root Release file dropped alone | A drop that leaves the parsed `Release` content and the bytes of the kept root files the same copies nothing | — |
| Root Release file copy | A root `Release`, `InRelease`, or `Release.gpg` is not fetched again to copy it, so one the source replaces or stops publishing after the load does not fail the transfer → [CRYPTO.md](CRYPTO.md#verification-order) | — |
| Failed re-read | The re-read after a pass loads and verifies the source as the first load does, so a source that no longer loads fails the run → [STORAGE.md](STORAGE.md#transaction-outcome) | As the first load: root files → [CRYPTO.md](CRYPTO.md#gpg), indices → [Index loading](#index-loading) |
| Signature replaced mid-sync | The re-read after a pass compares the Release content alone, so a signature replaced after the load by one that still verifies is left to the next sync | — |
| Later pass | A pass after the source changed mid-sync reloads the target through the transaction first, so agreement compares against the Release the previous pass staged | — |
| Unsettled source | A source whose Release hash still differs after `MAX_UPDATED_REPO_RETRIES` (4) passes is not read again: the run commits the last pass, which matches the Release it loaded | Logged as a warning |
| Payload naming an index | A stanza `Filename` that is the storage path of a key the root Release lists is an index, not a payload, unless the package key row or, in a flat layout, the flat index name row refuses the key → [Filename safety](#filename-safety) | Dropped from the package set and logged |
| Payload a per-arch Release lists | A `Packages` own-tree payload → [Filename safety](#filename-safety) that only a per-arch `Release` lists is a payload, since the index set reads the root Release alone; verification → [CRYPTO.md](CRYPTO.md#verification-order) | — |
| Payload naming an index effect | The rules above alone decide whether that path is copied or deleted, so selection cannot disagree with the payload copy → [CRYPTO.md](CRYPTO.md#verification-order) | — |
| Payload the root Release lists | The digest the source's root Release lists for a payload, not its stanza's, decides whether a sync replaces a held copy, as it decides verification → [CRYPTO.md](CRYPTO.md#verification-order) | — |
| Payload both root Releases list alike | The digests of one the target's root Release records alike are not checked, unless its stanza is new or changed; its size still is, under the held payload of another size row | — |
| Payload only the target's root Release lists | The source's stanza decides, as it decides verification once the entry is gone; the digests of one that agrees with the target's entry are not checked, unless it is new or changed, but its size is → [CRYPTO.md](CRYPTO.md#verification-order) | — |
| Held payload of another size | A full sync copies a held payload again, though no index changed, when its listed size matches the `Size` of no source record that may verify it → [CRYPTO.md](CRYPTO.md#verification-order); one whose digest metadata matches the source and records the listed size is kept | Logged as a warning; the copy follows the shared root payload replace row |
| Held payload of a wrong source `Size` | Without digest metadata that keeps it under the row above, one the source overstates is copied once, which records that metadata, and one it understates fails every full sync, unless `--verify-existing` finds it to match the target's indices and the source, and so records it; the shared root held bytes row may keep either | Understated → `ChecksumException` (Distrustful) → [Object sizes](#object-sizes) |
| Held payload linked out of the root | On `fs://`, a file link that leaves the storage root lists with size 0, so unless a source record that may verify it gives `Size: 0`, a full sync reads its metadata, which storage refuses through such a link → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi) | → `StorageException` (Generic), before any transfer |
| Held payload size not compared | No size is compared when any source record that may verify the payload has no well-formed `Size` → [Object sizes](#object-sizes), when the target cannot list, or under `--indices-only` or `--skip-verify` | — |
| Held payload of the same size | A sync plans no copy of a held payload whose other bytes have the recorded size when no index or root Release change names it, and does not read it back; `--verify-existing` or `check` finds it → [CRYPTO.md](CRYPTO.md#verification-failures) | — |
| Held payload under `--skip-verify` | A sync replaces no held payload, whatever its stanza or the Release records; `--verify-existing` on a later run without the flag finds an outdated one | — |
| Payload spelled like an index key | A stanza `Filename` outside the layout that only reads like a listed key, as `main/dep11/icons-64x64.tar.gz` at the storage root, is a payload | — |
| Payload naming a root Release file | A stanza `Filename` naming the root `Release`, `InRelease`, or `Release.gpg`, as a flat repository's can, names no package file → [Filename safety](#filename-safety); the root Release file rows above decide its copy and deletion | — |
| Remove of a non-package path | `remove` drops a stanza that names an index, under the payload naming an index row, or no package file → [Filename safety](#filename-safety), and keeps the file | Logged |

## Purge scope

An orphan is a held path inside the scope of the checked layout that is no payload of a loaded index
→ [Filename safety](#filename-safety), no selected index, and no own root Release file, and that the
shared root rules let a check delete → [Index selection](#index-selection). `check` reports orphans
and `check --fix` deletes them. The scope is implemented by `RepoParams.in_purge_scope()` in
`repo/params.py`.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Outside the scope | Never an orphan: not reported, not counted as an error, not deleted, since the storage root may hold other repositories and files | — |
| Componented scope | The own `dists/<dist>/` and `pool/` | — |
| Flat scope | The own `<dist>/` | — |
| Rootless flat scope | Only a key with no `/` that is a binary package or a flat index name → [Filename safety](#filename-safety); never a source package file name, as `icons-foo_1.tar.gz`, since no `Sources` stanza can list one there → [Sources stanzas](#sources-stanzas) | — |
| Payload outside the scope | A listed payload may lie outside, as `debs/x.deb`, or `pool/x.deb` in a flat layout: it is verified like any other, and no check reports or purges it once no index lists it | — |

## Index exclude globs

| Rule | Constraint | Failure |
| -- | -- | -- |
| Value | Comma-separated `fnmatch` globs; the empty string excludes nothing | — |
| Empty token | Dropped, so `a,,b` excludes two globs | — |
| Match target | The path as the root Release lists it, relative to the layout prefix | — |
| Matching | Case-sensitive; `*` crosses `/` | — |
| Scope | Every candidate index, discovered while parsing as well as listed in the Release; the root `Release`, `Release.gpg`, and `InRelease` are never filtered | — |
| Load | A load ignores the globs, so a held excluded index is still read and verified → [Index loading](#index-loading) | — |
| Effect | An excluded index is not mirrored; a held copy falls under the parsed index, stale index, and sync orphans rows → [Index selection](#index-selection) | — |

## Object sizes

Release files, stored indices, and `.changes` files are read by `read_capped()` in
`repo/compress.py` through txstore's capped `get` →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi), so each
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
| Sync transfer | At most the largest `Size` of the records `Repo.verify_checksum` checks the object against → [CRYPTO.md](CRYPTO.md#verification-order). | Larger than recorded → `ChecksumException` (Distrustful), not retried, unless the object is an absent entry not served intact → [Index selection](#index-selection) |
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
| Empty compressed index | A compressed index of no bytes, or of NUL bytes only, is refused, even with a matching digest or with digest checks off; an uncompressed one of no bytes lists nothing. | → `PackagesException` (Read) |
| LZMA dictionary | An `.xz` or `.lzma` stream asking for a dictionary over 128 MiB is refused before it is allocated. | → `PackagesException` (Read) |
| Stream padding | Any run of NUL bytes between or after compressed streams is skipped. | — |
| Encoding | The decoded index is UTF-8, as Debian Policy 5.1 requires of control data. | → `PackagesException` (Read) |
| Stanza separation | A blank or whitespace-only line ends a stanza, as Debian Policy 5.1 allows. | — |
| Line ends | CRLF line ends are read as LF. | — |

## Index loading

Implemented by `Component.load()` in `repo/component.py`, called through `Repo.load()` with an
`IndexLoad` mode: `STRICT` for the `sync` source and shared-root claims, `WRITABLE` for `insert` and
`remove`, `PURGE` for `check --fix`, `READ_ONLY` for the rest. `remove` also calls
`Component.load()` directly, `STRICT`, for the held componented indices its own load left out or
skipped → [Index selection](#index-selection). `insert` calls it, `WRITABLE`, through
`RepoRW.load_unloaded()`. `RepoRW.kept_payloads()` loads the `Packages` or `Sources` container
alone, for the unselected indices a `sync` keeps → [Index selection](#index-selection).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Unlisted index file | A per-arch `Release`, `Packages*`, or `Sources*` file the root Release digest block does not list is absent, as apt reads it: never probed or read, even with `--skip-verify`. | — |
| Missing index | An arch whose root Release lists no `Packages*` file present in storage, whatever its form, or no `Sources*` file for `source`, is skipped; only a strict load refuses it. | Strict → `ComponentException` (Read) |
| Several index forms | The compressed forms of one index are taken as the same content: a load reads and verifies only the first one held, in the [compression preference](#repository-index-paths) order, and never compares them. | — |
| Unsupported index form | A form no codec reads, as `Packages.zst`, is ignored beside a held readable form of the same index. | — |
| Insert into an unloaded index | Before the transfer of each package, `insert` loads every index the package goes to that its own load left out and the root Release lists, as one of a component the source string does not name or an arch the Release does not declare, and adds to it. | — |
| Started index | `insert` starts a missing binary index with a fresh per-arch `Release`, written over any unlisted one and listed in the root Release; no other write touches an unlisted one. | — |
| Unreadable index | An index that exists but does not decode, is held only in a form no codec reads, passes the size cap, or holds a bad `Sources` stanza, or one whose per-arch Release storage fails to read. | Strict or `check --fix` → `ComponentException` (Read) |
| Unreadable binary index | An unreadable index of a binary architecture stops the `WRITABLE` load of `insert` and `remove`: either command would otherwise replace that index or delete what it lists. | → `ComponentException` (Read) |
| Refused index form | A listed form an `http://` or `https://` storage answers with 403 or 410 when probed is passed over like a missing one while another readable form is found: Amazon S3 answers 403 for a missing key to a client that may not list the bucket. Its copy by a `sync` → [Index selection](#index-selection). | No readable form found → index storage failure |
| Refused per-arch Release | A listed per-arch `Release` refused that way is taken as missing: the index loads without it, and the root Release still verifies the index. | — |
| Index storage failure | Storage fails while probing for or reading a listed index, save under the refused index form row: a backend failure, not an unreadable index, so every mode stops, the skipping ones included. | → `StorageException` (Generic) |
| Index form storage cannot name | A listed form no codec reads, whose name storage cannot hold, is an index storage failure when no readable form of the index is held. | → `StorageException` (Generic) |
| Skipped unreadable index | `list`, `dump`, `stats`, `check` without `--fix`, and the `sync` target, which plans from the source, skip an unreadable index with a warning naming its cause, such as a refused redirect. The read of an unselected index by a `sync` → [Index selection](#index-selection). | Logged |
| Sources index | A mirrored `Sources` index is never written, so the `WRITABLE` load of `insert` and `remove` skips an unreadable one; the later read by `remove` → [Index selection](#index-selection). | Logged |
| Index digest | A digest mismatch is never skipped; the `sync` target resets instead → [Index selection](#index-selection). | → `ChecksumException` (Distrustful) |

## Field names

Implemented by `FieldMap` in `repo/stanza.py`, which holds the fields of a `Package`, `Changes`,
`Release`, and `Sources` stanza. Debian Policy 5.1 field names ignore case.

| Rule | Constraint | Failure |
| -- | -- | -- |
| Case | Names are compared without ASCII case, as apt and dpkg read them: `filename:` is `Filename`. | — |
| Non-ASCII | Only ASCII letters fold, as apt's `strncasecmp` compares them: the Kelvin sign is not `K`. | — |
| Spelling | The first spelling of a name is kept, so a stanza is written with one field per name; which repeated value survives → [Repeated fields](#repeated-fields). | — |
| `.deb` control | `Filename`, `Size`, and every digest field the control file names, in any case, are dropped; debkit sets them from the pool key and the payload. | — |

## Package stanzas

Parsed and written by `Package.parse()` and `Package.serialize()` through `debian.deb822`; names
compared → [Field names](#field-names).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Mandatory | `Package`, `Filename`, and `Size` are present. | → `PackageException` (Read) |
| Multi-line value | Continuation lines are kept, so a rewritten index carries `Description` and `Conffiles` unchanged. | — |
| Encoding | Values are written verbatim as UTF-8; no MIME encoding or rewrapping. | — |
| Single-line field | `Package`, `Filename`, `Size`, and every digest field hold no line break. | → `PackageException` (Read) |

## Release fields

Parsed by `Release.parse()` through the email parser and written by `Release.serialize()` through
`debian.deb822`; the hash blocks → [CRYPTO.md](CRYPTO.md#checksums); names compared →
[Field names](#field-names).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Multi-line value | Continuation lines are kept, so a folded `Description` or a wrapped `Architectures` survives a rewrite; a save writes `Components`, and an `Architectures` it adds to, on one line → [Repository index paths](#repository-index-paths). | — |
| Encoding | Values are written verbatim as UTF-8; no MIME encoding, date reformatting, or rewrapping. | — |
| Blank continuation | A continuation line of only spaces or tabs, which apt continues over but a deb822 reader ends the stanza at, is written as ` .`, the empty-line form. | — |

## Sources stanzas

Parsed by `Sources._expand_stanza()`; names compared → [Field names](#field-names). Each stanza
names several payload files under one `Directory`; every file becomes one record keyed by
`<directory>/<name>`.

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
| Unsafe key | txstore's `is_unsafe_path()`, shared by every caller below → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#filename-safety). | — |
| `Packages.remove()` | Matched package filename passes the unsafe-key rule. | → `PackagesException` (Read) |
| `RepoSync` index set | Release-listed index key and path pass the unsafe-key rule. | Entry dropped from the index set and logged |
| Package key | In a componented layout, a key the root Release lists is an index unless it ends like a binary package under the payload file name row; `RepoParams.is_index_key()`. | Entry dropped from the index set and logged |
| Package key effect | A file whose key that rule refuses is a payload only under the own-tree payload row, else an orphan → [Purge scope](#purge-scope). | — |
| Flat index name | In a flat layout, a key the root Release lists is an index only when it holds no `/` and is `Packages`, `Sources`, `Contents-*`, `Translation-*`, `Commands-*`, `Components-*.yml`, or `icons-*.tar`, where `*` holds no `.`, plain or compressed; `RepoParams.is_index_key()`. | Entry dropped from the index set and logged |
| Flat index suffix | Compressed means one of `.gz`, `.bz2`, `.xz`, `.lzma`, `.lz4`, or `.zst` after that name, whether or not debkit reads the form; any other suffix, as in `Packages.gpg`, names no index. | As the flat index name row |
| Flat index name effect | A key that rule refuses is never copied or deleted as an index, since the flat directory may hold other content, at the storage root every other repository; a package file a stanza names there is a payload. | — |
| Flat listed orphan | A held file whose key that rule refuses, and that is no payload, is an orphan inside the purge scope even when the own root Release lists it → [Purge scope](#purge-scope). | — |
| `Packages` index parse | Stanza `Filename`, POSIX-normalized, passes `is_safe_name()`: not empty, not `.`, and the unsafe-key rule. | Stanza dropped from the container and logged |
| Index tree | In a componented layout, a stanza `Filename` or `Directory` is not `dists` nor under `dists/`, where every dist sharing the root keeps its Release and indices; a `Packages` own-tree payload is exempt, a `Sources` `Directory` never is. | `Packages`: stanza dropped and logged; `Sources` → `PackagesException` (Read) |
| Payload file name | A stanza path is a payload only when it ends, in exact case, like a binary package (`.deb`, `.udeb`, `.ddeb`) or a source package file (`.dsc`, `.diff.gz`, `.tar` with a suffix of the flat index suffix row, `.asc` after that suffix, `.git`, `.gitshallow`); `is_package_file()`. | Dropped from the package set and logged |
| Payload file name effect | A path that rule refuses is never copied, verified, counted missing, or deleted as a payload; its stanza stays in the index, and a held file inside the purge scope is still an orphan → [Purge scope](#purge-scope). It may be anyone's file in a shared root. | — |
| Own-tree payload | A `Packages` stanza `Filename` under the exact own `dists/<dist>/`, compared in exact case, that ends like a binary package under the payload file name row is a payload, as Docker, MongoDB, pgAdmin, and Proxmox place them; `RepoParams.is_own_tree_payload()`. | — |
| Own-tree payload suffix | Assumed, not checked: Debian names no index, Release, signature, or `by-hash` key with an own-tree payload suffix; a `Filename` the root Release lists follows the package key row. | — |
| `Sources` payload | Stanza `Directory`, each listed file name, and the joined payload key → [Sources stanzas](#sources-stanzas). | → `PackagesException` (Read) |
| Insert `Package` name | The `.deb` control `Package` field is present and a Debian Policy name, `^[a-z0-9][a-z0-9+.-]+$`, checked before the transfer. | → `DebFileException` (Read) |
| Insert source name | The control `Source` field, a trailing ` (<version>)` stripped, else the `Package` field, is a Debian Policy name as above, checked before the transfer. | → `DebFileException` (Read) |
| Insert version | The control `Version` field is present and a Debian Policy version, `^(?:[0-9]+:)?[A-Za-z0-9][A-Za-z0-9.+~-]*$` not ending in `-`, checked before the transfer. | → `DebFileException` (Read) |
| Insert pool path | The Debian source pool key `pool/[<component>/]<prefix>/<source>/<upload file name>` from `pool_path()` in `repo/params.py` passes the unsafe-key rule, checked before the transfer. | → `DebFileException` (Read) |
| Insert pool object | A pool key the target already holds is replaced only by identical bytes: every dist of the root and every arch index may list it, and their records name the bytes it holds. An identical upload passes. | Different bytes → `ActionException` (Generic), the staged transfer discarded |
| Insert pool object record | An insert drops the entry a flat root `Release` holds for its pool key when it records other bytes or no SHA digest, since it would outrank the stanza → [CRYPTO.md](CRYPTO.md#verification-order). The drop is saved even when no stanza changes. | — |
| Insert pool prefix | `lib` and the next letter for a source name longer than 3 starting with `lib`, else its first letter. | — |
| `.changes` file list | Every `Checksums-Sha256` entry is a bare file name: no `/` segment, and it passes `is_safe_name()`. | → `ChangesException` (Read) |
| Storage paths | Confinement, reserved names, and footmark reclaim → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#filename-safety). | → `StorageException` (Generic) |

## Control file encoding

Implemented by `DebFile.get_package()`, `Changes.parse()`, and `Release.parse()`. Debian Policy 5.1
requires UTF-8 control data; indices → [Index decoding](#index-decoding).

| Rule | Constraint | Failure |
| -- | -- | -- |
| `.deb` control file | UTF-8, checked before the transfer. | → `DebFileException` (Read) |
| `.changes` file | UTF-8; a clearsigned one is checked on its signed body. | → `ChangesException` (Read) |
| `Release` | UTF-8, else read as latin-1, as some repositories publish it; an `InRelease` body is decoded the same way. | — |

## Repeated fields

Implemented by `Changes.parse()`, `Release.parse()`, and the `Sources` stanza expansion; names
compared → [Field names](#field-names). `Package.parse()` reads stanzas through `debian.deb822`,
which keeps the last value.

| Rule | Constraint | Failure |
| -- | -- | -- |
| `.changes` | No field appears twice, as dpkg refuses one: its digests and architectures gate the insert. | → `ChangesException` (Read) |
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
| Unreadable line | A line that is neither a field, a continuation, nor empty, such as one with no colon, a space before the colon, or a bare CR, would end the fields and hide the rest. A `Release` is checked after its unindented-continuation repair, which does not cross an empty line. | `.changes` → `ChangesException` (Read); `Release` → `ReleaseReadException` (Read); `Sources` stanza → `PackagesException` (Read) |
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
| Format | RFC 2822 date as `email.utils.parsedate_to_datetime` reads it, e.g. `Sat, 10 Jun 2023 08:47:46 UTC`, or an asctime date. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| asctime | Three-letter weekday without `,`, three-letter month, one- or two-digit day, `hh:mm:ss`, and four-digit year, in any letter case and in ASCII letters, digits, and blanks, e.g. `Wed Dec  9 00:36:17 2026` as OBS writes it; read as UTC, as apt reads it. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Fallback | Any other value, such as one with a zone, trailing text, or no weekday, is an RFC 2822 date and meets the Tokens and Zone rows. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Tokens | In an RFC 2822 date, a leading weekday, a token ending in `,` or a weekday name, is dropped; exactly five tokens remain, the last the zone, in the order `email.utils` reads. Any other count is refused, so a named zone cannot hide before an accepted last token. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Zone | In an RFC 2822 date, last token `UTC`, `GMT`, `UT`, `Z`, or a numeric `+hhmm` / `-hhmm` offset; `-0000` is read as UTC. A named zone such as `CEST`, a missing zone, or trailing text is refused, since it would otherwise read silently as UTC. | Rejected by the parser → [CRYPTO.md](CRYPTO.md#release-freshness) |
| Century | In either form, a year below 100 reads as `email.utils` reads it: 20xx up to 68, 19xx from 69, e.g. `0049` is 2049. | — |

## Package pattern matching

Implemented by `pkg_pattern_type()` in `argtypes.py` for `--pkg-pattern` and `DEBKIT_PKG_PATTERN`,
before the target is read; `Packages.remove()` matches the compiled patterns; flag →
[CONFIG.md](CONFIG.md#remove).

| Rule | Constraint | Failure |
| -- | -- | -- |
| Shape | Non-empty JSON object mapping package field names to regex strings; any field, no allow-list. | Invalid JSON, another JSON type, `{}`, or a non-string value → `ArgumentTypeError` (Usage) |
| Match | Every supplied field pattern matches, using `re.search` without anchoring. | — |
| Field name | A key names a package field; names compared → [Field names](#field-names). | — |
| Length | At most 500 characters per pattern; checked before compilation. | Longer → `ArgumentTypeError` (Usage) |
| Backtracking | Patterns are trusted operator input and are not checked for catastrophic backtracking; anyone who sets the pattern can already remove every package. | — |
| Compiles | Every pattern compiles with `re.compile`. | `re.error` → `ArgumentTypeError` (Usage) |

## Architectures

Used by every command that loads a repository; flag → [CONFIG.md](CONFIG.md#sync). The token rule is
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
| `all` alone | When no `--architectures` token selects, as with an empty value or in a command without the flag, `all` is selected only when `Architectures` lists it and keeps no other token but `source`; beside another it is skipped. | — |
| `all` index | In a componented layout, a load of a selected binary architecture also loads each selected component's `binary-all` index, as apt does, when `Architectures` lists `all` or has no token, and `No-Support-for-Architecture-all` does not name `Packages`. | As for a selected architecture → [Index loading](#index-loading) |
| `all` index not listed | Unless `all` is itself selected, a component whose `binary-all/Packages*` the root Release does not list loads without it. | `all` selected → [Index loading](#index-loading) |
| `all` index apt ignores | Where apt does not read it, `binary-all` is loaded only when `all` is selected; whether it is mirrored → [Index selection](#index-selection). | — |
| `all` index and `remove` | `remove` drops a package from a loaded `binary-all` index as from any other. | — |
| No Release token | A root Release with neither `Architectures` nor a valid `Architecture` token selects the empty arch in a flat repo; a componented one selects each arch its digest block lists `<component>/binary-<arch>/Packages*` for, under the token rule, `all` skipped. | Bad token dropped and logged |
| No architecture | A load of the `sync` source or for `check --fix` that selects no architecture is refused, in a flat layout too: it loads nothing, so the sync or the fix would delete every package the target lists. | → `RepoReadException` (Read) |
| Upload token | Every `.changes` `Architecture` token and the `.deb` control `Architecture` follow the token rule, checked before the transfer. | → `ActionException` (Generic) |
| Index slot | `Component.insert_pkg` refuses an arch that is neither empty nor a token, whatever its caller checked. | → `ComponentException` (Read) |
| Insert target | A `.deb` goes to its control `Architecture` alone; an `all` or missing one goes to every root Release architecture but `source` and `all`. The `.changes` field and its file order play no part. | — |
| No binary target | An `all` or arch-less `.deb` while the root Release lists no architecture but `source` and `all`, refused before its transfer. | → `ActionException` (Generic) |
| `source` | Selects the source pseudo-architecture: `<component>/source/Sources*` is parsed and every payload it lists joins the package set. The index is mirrored, never regenerated. | — |

## S3 canned ACLs

Implemented by `object_acl_type()` and `bucket_acl_type()` in `argtypes.py` over txstore's
`parse_object_acl()` and `parse_bucket_acl()`; values →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#s3-canned-acls).

| Rule | Constraint | Failure |
| -- | -- | -- |
| `--s3-default-acl` | An object canned ACL, or `none` to send no ACL. | Other → `ArgumentTypeError` (Usage) |
| `--s3-bucket-acl` | A bucket canned ACL. | Other → `ArgumentTypeError` (Usage) |

## Maintenance

Add the rule here with its failure notation, add success and failure tests per
[TESTING.md](TESTING.md#required-coverage), and add a new class to
[EXCEPTIONS.md](EXCEPTIONS.md#domain-exceptions) when one is introduced. A rule txstore owns is
linked, never restated.
