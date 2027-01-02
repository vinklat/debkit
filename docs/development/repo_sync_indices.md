# Index selection

Explains how [`Repo`](../../src/debkit/repo/__init__.py) decides which index files a mirror copies
and a `check` expects, and why that set is now read from the signed root `Release` instead of
rebuilt by name. Rules are owned by [CONFIG.md](../../CONFIG.md#sync) (flags),
[VALIDATION.md](../../VALIDATION.md#repository-index-paths) (index paths),
[VALIDATION.md](../../VALIDATION.md#index-selection) (selection and skip rules),
[VALIDATION.md](../../VALIDATION.md#purge-scope) (which unclaimed files a `check` may delete),
[VALIDATION.md](../../VALIDATION.md#architectures) (which architectures load, `binary-all`
included), [VALIDATION.md](../../VALIDATION.md#index-loading) (which listed files load),
[VALIDATION.md](../../VALIDATION.md#field-names) (index field names),
[VALIDATION.md](../../VALIDATION.md#index-exclude-globs) (exclude globs),
[VALIDATION.md](../../VALIDATION.md#filename-safety) (unsafe listed paths dropped, payload file
names, own-tree payloads kept), [STYLE.md](../../STYLE.md#logging) (capped warnings),
[CRYPTO.md](../../CRYPTO.md#verification-order) (checksum sources),
[VALIDATION.md](../../VALIDATION.md#object-sizes) (index copy caps), and
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi)
(`exists` and `get_metadata`). The surrounding subcommand flow is in
[action_sync.md](action_sync.md); the user-facing walkthrough is in
[examples.md](../guides/examples.md#mirror-a-repository).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| Layout prefix | `repo/params.py` | `RepoParams.indices_path()` maps a Release-relative key to a storage path |
| Layout inverse | `repo/params.py` | `RepoParams.release_key()` maps a storage path back to its Release key |
| Path safety | txstore | `is_unsafe_path()` rejects an unsafe index key → [VALIDATION.md](../../VALIDATION.md#filename-safety) |
| Source payloads | `repo/sources.py` | `Sources` expands each stanza into one package per payload file |
| Payload paths | `repo/__init__.py`, `repo/params.py` | `Repo.only_payloads()` filters binary and source stanza paths → [VALIDATION.md](../../VALIDATION.md#index-selection), with `is_package_file()` for the name → [VALIDATION.md](../../VALIDATION.md#filename-safety) |
| Index keys | `repo/params.py`, `repo/__init__.py`, `repo/release.py` | `RepoParams.is_index_key()` reports whether a listed key can be an index of the layout; `Repo._get_indices()`, `Repo.only_payloads()`, and `Release.listed_indices()` apply it → [VALIDATION.md](../../VALIDATION.md#filename-safety) |
| Purge scope | `repo/params.py`, `repo/repo_rw.py` | `RepoParams.in_purge_scope()` filters the unclaimed paths `RepoRW.consistency_lists()` finds; for a flat layout at the storage root it applies `BINARY_PACKAGE_SUFFIXES` and `is_index_key()`, so widening either widens what `check --fix` deletes, and keeps an index name that `is_package_file()` reads as a source package file → [VALIDATION.md](../../VALIDATION.md#purge-scope) |
| Index tree payloads | `repo/params.py`, `repo/packages.py`, `repo/sources.py` | `RepoParams.is_index_tree_key()` reports a key under `dists/`: `Packages` drops and logs the stanza unless `RepoParams.is_own_tree_payload()` exempts it, `Sources` refuses its `Directory` → [VALIDATION.md](../../VALIDATION.md#filename-safety) |
| Manifest | `repo/release.py` | `IndexEntry`, `Release.listed_files()` over the digest block, and `Release.listed_indices()`, the index keys alone; `select_from_release()` → `ReleaseSelection`: the selected components and archs, the root Release `declared` tokens, and the `listed` index-path architectures → [VALIDATION.md](../../VALIDATION.md#architectures); it logs nothing → [STYLE.md](../../STYLE.md#logging) |
| Selection | `repo/index_selection.py` | `IndexSelection.selects()` applies the selection rules to one key; `ComponentNames` splits it into its component and the rest, which the structural rules read → [VALIDATION.md](../../VALIDATION.md#index-selection) |
| Index set | `repo/__init__.py` | `Repo._get_indices()` takes one selection through `Repo._select()`, which logs what it dropped, and builds path → `IndexTarget` (expected digests, and whether a parse proved the path) |
| Shared root | `repo/shared_root.py` | `shared_root_claims()` loads every other `dists/<dist>/`; `SharedRoot.deletable()` keeps what it claims, `SharedRoot.replaceable()` what it pins |
| Unselected index payloads | `repo/repo_sync.py`, `repo/repo_rw.py` | `RepoSync._kept_payloads()` picks the held indices the sync keeps; `RepoRW.kept_payloads()` reads what they list → [VALIDATION.md](../../VALIDATION.md#index-selection) |
| Copy reduction | `repo/repo_sync.py` | `RepoSync._reduce_indices()` drops indices the target already holds unchanged |
| Transfer skip | `repo/repo_sync.py` | `RepoSync.sync()` skips an unproven index whose transfer finds it missing, refused, or damaged at the source |
| Transfer cap | `repo/__init__.py`, `repo/hashes.py`, `repo/repo_sync.py` | `Repo.max_recorded_size()` takes the largest `Size` its checked records list (`largest_recorded_size()`); `RepoSync._transfer_file` refuses past it via `refuse_past_recorded_size()` → [VALIDATION.md](../../VALIDATION.md#object-sizes) |
| Flag wiring | `action/action_sync.py` | `--architectures` and `--indices-exclude` reach both repo params |

## Activity diagram

Three hand-written discoverers used to decide the set, each looking for one filename shape. Any
other index the Release listed was neither copied nor recognized, so `build_sync_lists` deleted it
from the target as an orphan and apt got a 404 for it.

Now the digest block of the root Release is the manifest. Every path it lists is a candidate,
filtered by selection rules and by what the source actually publishes.

![Activity diagram](diagrams/repo-sync-indices-activity.svg)

## Sequence diagram

![Sequence diagram](diagrams/repo-sync-indices-sequence.svg)

## Details that matter

- Publication is settled by the transfer itself; the source is never probed. A Release lists paths
  the repository never publishes, and an `exists()` per absent entry cost about a hundred round
  trips on every no-op run against a source that is usually HTTP. `build_sync_lists` instead returns
  the copied entries no load or parse proved, and `RepoSync.sync` skips one whose transfer raises
  `StorageNotFoundException`, at debug level and without a retry. Any other object missing at the
  source, except a root Release file, which is not fetched again, still fails the run after the
  retries → `RepoSyncException` (Sync) → [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups). A
  held entry is never skippable: an earlier transfer proved the source publishes it, so a changed
  digest is a republish. Indices discovered while parsing are already known to exist.
- A source can fail to publish an entry without a 404. Amazon S3 answers 403 for a missing key to a
  client that may not list the bucket, and packages.icinga.com serves the `.gz` bytes under the
  uncompressed name. Either one used to fail the whole sync, so such a repository could be mirrored
  only with an `--indices-exclude` glob for each broken index. `RepoSync.sync` now skips an unproven
  entry on both, with a warning, since unlike a 404 either can also mean a fault at the source;
  `UNPUBLISHED_STATUSES` in `repo/probe.py` holds the statuses. Which failures are still retried and
  fail the run, a refusal by an `s3://` source among them →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- A source that answers 403 for every missing key logs one warning for each unproven entry it never
  ships. The load probes the root Release files and each listed `Packages`, `Sources`, and per-arch
  `Release` through `Probe`, which reads a refused one as missing. Since a refusal can also mean
  that access is denied, a load that needs the file raises the refusal instead →
  [VALIDATION.md](../../VALIDATION.md#index-loading), [CRYPTO.md](../../CRYPTO.md#gpg). A refused
  form is not among those the load found, so one the target lacks stays unproven and its transfer is
  skipped, while a held one follows the held entry rule above. A load also proves every form it
  finds, not only the one it reads, so a damaged bare `Packages` beside a good `Packages.gz` fails
  the run → [VALIDATION.md](../../VALIDATION.md#index-selection).
- Agreeing Release blocks settle only an entry the target holds, and save it the metadata round
  trip. They do not settle an absent one: the last sync copies the Release whether or not it copied
  the object, so an entry skipped once has its digest recorded anyway →
  [VALIDATION.md](../../VALIDATION.md#index-selection). A forced pass therefore attempts every
  absent entry, and the uncompressed variants an archive lists and never ships cost one failed read
  each, dozens per Release, only on a pass that copies something anyway. A later pass of the same
  sync compares against the Release the previous pass staged, because `ActionSync` reloads the
  target through the transaction before it.
- A target reset after a checksum failure settles nothing: its stored metadata was written with the
  bytes the failed check distrusts, so every index it holds is copied again →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- A sync deletes by name, not by complement → [VALIDATION.md](../../VALIDATION.md#index-selection).
  `RepoSync._dropped_indices()` plans the indices apart from the payloads, from
  `RepoRW.own_index_paths()`. Before, a sync took unrelated files and other repositories of the same
  root. If a full sync kept an index the target parsed, as one of a component only the target URL
  names, it would leave objects that 404 and make every later sync copy the indices again. What
  becomes of a held copy no longer selected → [VALIDATION.md](../../VALIDATION.md#index-selection).
- `RepoSync._stale_indices()` adds the unselected indices the source changed. A sync that kept a
  dropped architecture's `Packages.gz` beside a new `Release` left a mirror that `list`, `insert`,
  and `remove` refused, and with an excluded `Packages.xz` even `check --fix`, since a load ignores
  the globs → [VALIDATION.md](../../VALIDATION.md#index-exclude-globs). The target's Release alone
  cannot condemn an index: it is older than the bytes once the sync of a nested dist refreshed them,
  and records nothing after a reset. It can only spare the read →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- `RepoSync.build_sync_lists()` plans the dropped indices before the payloads: an unselected index
  the sync keeps can still list a payload the selected ones dropped. `RepoRW.kept_payloads()` reads
  it by the source's Release, since the target's can be older than the bytes, and without the forms
  the sync replaces or deletes, since a load could prefer one to the kept form. It tolerates one
  that does not load, where `remove` stops: a corrupt index nobody mirrors any more must not block a
  sync → [VALIDATION.md](../../VALIDATION.md#index-selection).
- `Repo._get_indices()` keeps a selected index the source lists but does not publish, so its absence
  there never reads as a drop. A listed root Release file is no such index: a sync deletes a held
  one the source load did not find. Which held indices a sync keeps, and why an absent one does not
  force the index pass → [VALIDATION.md](../../VALIDATION.md#index-selection).
- The root `Release`, `Release.gpg`, and `InRelease` files the load found map to no digests, even
  when a digest block names one, so they always copy when the index pass runs →
  [VALIDATION.md](../../VALIDATION.md#index-selection). When only a signature was replaced, they
  copy without that pass: no index can have changed, and with digests unchecked the pass would
  download every index again → [VALIDATION.md](../../VALIDATION.md#index-selection). A `Release.gpg`
  without a `Release` is skipped by the load, so it is never mirrored →
  [CRYPTO.md](../../CRYPTO.md#gpg). Each is written from the bytes the root Release load kept in
  `RootRelease.root_files`, so a source cannot pass the checks with one Release and serve another,
  and hosts serving different signatures do not fail the sync →
  [CRYPTO.md](../../CRYPTO.md#verification-order). `root_files` is keyed by storage path, because
  `release_key` also maps another file, as a `Release` at the storage root, to a root key →
  [CRYPTO.md](../../CRYPTO.md#verification-order).
- An architecture token is matched only against the architectures the repository knows: the selected
  set plus the kept root Release tokens (`ReleaseSelection.declared.kept`), from the one selection
  `Repo._get_indices()` takes through `Repo._select()`, which logs its dropped tokens once per
  repository → [STYLE.md](../../STYLE.md#logging), plus the ones it lists a `Packages` index for
  (`RootRelease.listed_arch_tokens()`). Before, the `Contents-i386.gz` of an undeclared `i386`
  stayed in a mirror without its packages. A name part that merely looks like one, such as
  `dep11/icons-64x64.tar.gz`, is left alone, and an `all` token never counts as unselected. Where
  several known architectures end at one token the longest owns it, so selecting `kfreebsd-amd64`
  keeps its indices even while plain `amd64` is unselected →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- `all` passes the selection without being a selected architecture, unless `--architectures` names
  it or, when that flag selects nothing, `Architectures` lists `all` and nothing else but `source`.
  `Repo.load()` adds it to the architectures of a component whose `binary-all` index apt reads, so
  its packages join the package set, while `insert`, whose targets `RepoRW.binary_archs()` names,
  never writes that index → [VALIDATION.md](../../VALIDATION.md#architectures).
- The token match cannot see a `binary-<name>/` directory whose name fails the token rule, as
  `x86_64`, and before it knew the listed architectures it missed an undeclared one too. Its indices
  were then mirrored whatever `--architectures` selected, without the payloads, since `Repo.load()`
  parses only the selected ones. The directory name is therefore compared with the selected
  architectures on its own, whatever is known →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- The mirrored Release still lists the indices left out that way. `shared_root_claims()` passes over
  an absent one only when its name is invalid, as `binary-x86_64/`, since no sync can ever bring it.
  An absent one of a valid architecture may be damage, so the dist reads as damaged and holds back
  every other dist of its root → [VALIDATION.md](../../VALIDATION.md#index-selection).
- Source indices follow the `source` architecture: `<component>/source/` keys, flat `Sources*`
  files, and `-source` tokens are mirrored only when it is selected, so a mirror never carries a
  `Sources` index whose payloads it lacks → [VALIDATION.md](../../VALIDATION.md#index-selection).
- `debian-installer` indices are never mirrored, for the same reason. `Packages` opens only
  `<component>/binary-<arch>/Packages*` and `<component>/source/Sources*`, so a d-i stanza is never
  parsed and its `.udeb` payloads never join the package set: mirroring the index would leave apt
  reading one whose objects 404 → [VALIDATION.md](../../VALIDATION.md#index-selection).
- Two more shapes carry that content from outside the directory, so each is matched on its own.
  `installer-<arch>/` image trees are a directory segment naming an architecture the repository
  knows: the Release lists their `MD5SUMS` and `SHA256SUMS` manifests, not the netboot images beside
  them, so mirroring one copies a checksum file for a tree the mirror does not hold.
  `Contents-udeb-<arch>` is a file name at the component or dists root, listing paths to the same
  udebs. Both name a selected architecture, so only this rule drops them →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- The component segment is a name the repository chose, so the structural rules read only the path
  below it. Before, a component such as `extra-armhf` lost every index under it whenever `armhf` was
  known but unselected, and the sync then deleted them from the target →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- A component nested below a selected one, as `main/debug` below a source string selecting `main`,
  has no `Component` loading its payloads. Before, its indices split at `main` and were mirrored, so
  apt read indices whose objects 404. The split now also reads the heads of listed indices, with the
  parser `shared_root` claims with, so `main/debug` stays out of that sync whether or not
  `Components` names it. Heads are remote, so the selection rules limit what they can change →
  [VALIDATION.md](../../VALIDATION.md#index-selection); a head that is a selected component followed
  only by index directories is a known gap → [ROADMAP.md](../../ROADMAP.md#known-deviations).
- A parsed stanza cannot put a dropped index back. Which `Filename` names an index rather than a
  payload → [VALIDATION.md](../../VALIDATION.md#index-selection). An index leaves the package set
  and the rules above settle it alone: otherwise a flat stanza naming an excluded
  `icons-64x64.tar.gz`, which the file name rule below accepts, would copy that index as an ordinary
  payload, and `check --fix` would spare it for being a package. A digest block need not list the
  root Release files, which a flat repository's stanza can name; that file name rule drops those.
  Before, a sync could delete the `Release` it had just copied. A componented Release reaches no
  pool object at the storage root, own-tree payloads rest on an assumed suffix rule, and
  `release_key` returns a path outside the layout as is, so `only_payloads()` also compares the
  key's storage path: no real payload is dropped →
  [VALIDATION.md](../../VALIDATION.md#index-selection),
  [VALIDATION.md](../../VALIDATION.md#filename-safety).
- `only_payloads()` reads the same digest block as the index set, the root one. Before, it read the
  per-arch ones too, so a package only such a `Release` listed was neither index nor payload: a sync
  left it out, and `check --fix` deleted a held one →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- A binary package the root Release lists is no index either. Before, a componented one passed for
  an index: index selection dropped `pool/...` below the dist, and a broken `main/pool/...` was
  skipped as an unproven index, so a sync succeeded without the package and `check` did not miss it.
  The rule tests only the binary package suffixes: the source package ones also match
  `icons-64x64.tar.gz` → [VALIDATION.md](../../VALIDATION.md#filename-safety).
- The file name rule for payloads guards the files of others in a shared root. Before, a source
  could name a file of the target root it has no part in, as a key or a flat repository's `Release`,
  so the sync overwrote it and a later one deleted it. The rule sits in this filter, not in the
  parser: a stanza the parser drops would vanish from an index that `insert` or `remove` rewrites →
  [VALIDATION.md](../../VALIDATION.md#filename-safety).
- The index name rule for a flat layout guards the same files from the `Release` side. A flat
  `Release` sits in a directory it does not own, so before, one listing `archive-key.gpg` or, at the
  storage root, `dists/bullseye/Release` made the sync overwrite that file and a later one delete
  it. `_get_indices()` applies the rule to source and target alike, so neither side can name such a
  file. `_unsourced_indices()` reads both digest blocks itself, and `_stale_indices()` the source's,
  both through `Release.listed_indices()`, which applies the rule for them. `only_payloads()`
  applies it too: a package the `Release` lists beside its stanza would otherwise be neither index
  nor payload, and leave the mirror → [VALIDATION.md](../../VALIDATION.md#filename-safety).
- A binary package under the own `dists/<dist>/` is a payload, so a source that keeps its packages
  there is not read as empty, which would delete every mirrored package →
  [VALIDATION.md](../../VALIDATION.md#filename-safety). The prefix test cannot tell a dist nested in
  the own tree from the own one → [ROADMAP.md](../../ROADMAP.md#known-deviations).
- `by-hash/` objects are not mirrored because the Release does not list them. apt falls back to the
  canonical index path after a 404 → [ROADMAP.md](../../ROADMAP.md#known-deviations).
- Index checksums need no new verification path: `Repo.verify_checksum` maps the path back through
  `RepoParams.release_key()`, and the Release digest blocks decide a key the root one lists →
  [CRYPTO.md](../../CRYPTO.md#verification-order). With digests checked, the same blocks cap the
  copy: an index past the largest `Size` they list is refused, and one a block lists with no usable
  `Size` copies uncapped → [VALIDATION.md](../../VALIDATION.md#object-sizes).
- The `--indices-exclude` globs filter the target's index set too, so a sync does not see a held
  copy of an excluded index as dropped. It deletes one as a stale index, or when only the target
  parsed it: a load ignores the globs, so `_unsourced_indices()` does too →
  [VALIDATION.md](../../VALIDATION.md#index-selection). A glob wide enough to match a `Packages`
  file produces a target apt cannot use.
- A Release-listed key that `is_unsafe_path()` rejects is dropped with a warning rather than
  raising, so one malformed or hostile record cannot stop a mirror →
  [VALIDATION.md](../../VALIDATION.md#filename-safety); the warnings are capped and logged once per
  repository → [STYLE.md](../../STYLE.md#logging).
- Only a file the root Release lists loads, so a per-arch `Release` it does not list never joins the
  index set → [VALIDATION.md](../../VALIDATION.md#index-loading).

## Testing notes

`tests/test_release.py` covers `listed_indices` across the three layouts, without a listed package,
keeps the last of a field repeated in another case, does not repair a continuation across an empty
line, and reads `Components`, `Architectures`, and a hash block named in any case and writes the
block in the `Algorithms` spelling; `tests/test_params.py` covers the `indices_path` / `release_key`
round trip and the index keys of both layouts; `is_unsafe_path` is txstore's and tested there →
[txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#filename-safety);
`tests/test_sources.py` covers the `Sources` expansion, reads its field names in any case, and keeps
the last of a field repeated in another case; `tests/test_index_selection.py` covers
`IndexSelection`, `ComponentNames`, and the head rules (`parse_listed_index`, `listed_index_heads`,
`ends_in_index_dir`); `tests/test_repo_rw.py` covers `shared_root_claims` and the `SharedRoot` keep
and replace decisions, nested and capped heads included; `tests/test_repo.py` covers the index set
leaving out a component nested below a selected one, the pinned index-directory deviation, and the
dropped index-directory and too-deep `Components` tokens, and `tests/test_action_sync.py` the sync
that neither mirrors nor deletes its indices, the check that reads one as an orphan, and the sync
that neither mirrors nor deletes one under an invalid `binary-<name>/` directory;
`tests/test_action_sync.py` also covers the sync that copies only the root Release files for a
replaced signature, with digests verified or not, the one that leaves a signature replaced after the
load to the next sync, the one that fails when the source lost its only signature by the re-read,
the one that writes the verified `Release` whatever a copy is served, the one that only deletes a
dropped root file, the ones that keep a file a flat `Release` lists under no index name, the ones
that mirror and delete an index or a package it lists, the ones that replace a held package once its
listed digest changes or its entry is dropped, and read none whose records agree, and the ones that
keep or delete a root file a flat repository's stanza names; `tests/test_repo_rw.py` covers the
check that does not report such a root file as missing; `tests/test_repo_sync.py` covers the index
set, skip, deletion, and flat-layout behavior in `build_sync_lists`, its capped,
once-per-repository, and quoted unsafe-path warnings, and the transfer skip in `sync` with the
statuses and proven indices that still fail; `tests/test_action_sync.py` covers the skip of a
damaged index on a real tree; `tests/test_argparser.py` and `tests/test_action_sync.py` cover the
flag and its hand-off to both repo params; `tests/test_repo.py` covers `max_recorded_size` across
Release blocks; `tests/test_repo_sync.py` covers the transfer cap and its refusal without retry, the
root file written from its loaded bytes, and the payload sharing its Release key;
`tests/test_action_sync.py` refuses a loaded index past its recorded `Size` at the source load,
before any copy; `tests/test_release.py` covers the `load_component` skip of an unlisted per-arch
`Release`, and `tests/test_action_sync.py` covers the sync that neither mirrors one nor deletes one
the target holds, and the check that reads one as an orphan; `tests/test_params.py` covers
`is_own_tree_payload` and pins the nested-dist deviation, `tests/test_packages.py` and
`tests/test_sources.py` the own-tree exemption and its `Sources` refusal, and
`tests/test_action_sync.py` mirroring, keeping, and deleting own-tree payloads, and, for one a
per-arch `Release` or the root one lists beside its stanza, also the check that reports it missing,
the sync that then copies it, and its removal; `tests/test_repo.py` covers that the stanza verifies
one only a per-arch `Release` lists, and `tests/test_action_sync.py` that the root `Release` digest
decides for one it lists, that a broken one fails the sync, and that one no stanza names is not
mirrored, stays when held, and is an orphan to `check`; `tests/test_params.py` covers
`is_package_file`, `tests/test_repo_rw.py` the remove and the check that leave a file alone that is
no package, and `tests/test_action_sync.py` the sync that keeps such a file, unrelated files, and
neighbours, the one that deletes a parsed index with its payloads, the one that deletes a stale
index, the ones that keep or delete a dropped payload an unselected index lists, `--indices-only`,
the orphans only `check --fix` purges, and the neighbours and files outside the purge scope it
keeps; `tests/test_params.py` covers the scope of each layout; `tests/test_repo_rw.py` covers which
payloads `kept_payloads` returns, past an index that does not load; `tests/test_release.py` covers
when apt reads `binary-all`, `tests/test_repo.py` which components load it and when `all` is
selected alone, and `tests/test_action_sync.py` the syncs that copy, delete, or leave out the
packages only it lists → [TESTING.md](../../TESTING.md#required-coverage).

## Related contracts

- [STYLE.md](../../STYLE.md#logging), [CONFIG.md](../../CONFIG.md#sync),
  [VALIDATION.md](../../VALIDATION.md#repository-index-paths),
  [VALIDATION.md](../../VALIDATION.md#filename-safety),
  [VALIDATION.md](../../VALIDATION.md#index-selection),
  [VALIDATION.md](../../VALIDATION.md#purge-scope),
  [VALIDATION.md](../../VALIDATION.md#architectures),
  [VALIDATION.md](../../VALIDATION.md#index-loading),
  [VALIDATION.md](../../VALIDATION.md#field-names),
  [VALIDATION.md](../../VALIDATION.md#index-exclude-globs),
  [CRYPTO.md](../../CRYPTO.md#verification-order),
  [VALIDATION.md](../../VALIDATION.md#object-sizes),
  [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi).
- Sibling pages: [action_sync.md](action_sync.md), [action_pkg_insert.md](action_pkg_insert.md),
  [action_pkg_remove.md](action_pkg_remove.md),
  [txstore class map](https://github.com/vinklat/txstore/blob/v0.1.9/docs/development/class.md).
