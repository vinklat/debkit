# Required test contract

Owns: required test coverage, harness rules, and gates. Routing →
[AGENTS.md](AGENTS.md#canonical-sources). Tests assert the owning contract directly; definitions are
not copied here.

## Harness and gates

- Run with `make test` → [SETUP.md](SETUP.md#test).
- Keep tests isolated: no real network, no real cloud account, no real user GPG home; a throwaway
  home from `tests/helpers/gpg.py` is allowed. Tests that run the gpg or zstd binary carry
  `requires_binary` from `tests/helpers/binaries.py`: they skip without it, except under `CI`, where
  they fail instead. S3-backed tests use the session-scoped `moto_server` fixture; CLI and action
  tests use `fake_pars`, both from `tests/conftest.py`.
- `tests/conftest.py` clears every `DEBKIT_*` and `TXSTORE_*` variable and the AWS profile and CA
  bundle variables, and points the AWS config files at `os.devnull`, before each test; a test sets
  one with `monkeypatch.setenv`. It restores the root logger, the quiet loggers, and the exception
  hooks `configure_logging` sets after each test.
- Factory helpers and storage stubs live in `tests/helpers/`; prefer them over ad-hoc setup. A real
  repository tree on disk comes from `tests/helpers/trees.py`.
- Import txstore through its façade only; a storage need its public names do not meet goes to
  txstore, not into a private import.
- Test the owning layer directly; do not rely on broader integration tests to cover a local rule.
- A rule that a stubbed `Release` or `Component` decides in a unit test also gets one case on a real
  tree over `StorageFS`, so the stub cannot hide a disagreement with the real class: the sync index
  set, copying, and Release skip rows, the check, and the shared root.
- Name test functions `test_<subject>_<scenario>`; parameterize cases that differ only in input.
- Keep every parameter set non-empty: `empty_parameter_set_mark = "fail_at_collect"` in
  `pyproject.toml` turns an empty set into a collection error, not a skip.

| Gate | Contract |
| -- | -- |
| Validation | Every rule in `VALIDATION.md` has a success and a failure case. |
| Configuration | Every `CONFIG.md` flag resolves in the [resolution order](CONFIG.md#resolution); `tests/test_argparser.py` holds the cases. |
| Exception classes | Every class debkit defines is raised in `src/` and named by a `pytest.raises` outside `tests/test_cli_main.py`, enforced by `check_docs.py`; txstore classes are exempt, since txstore owns their raising. |
| Exit groups | Every exit group is asserted by message in `tests/test_cli_main.py`. |
| Public methods | Every validator and public method has at least one success and one failure case. |
| Coverage | `make test` measures `debkit` and fails below the branch-coverage `fail_under` in `pyproject.toml`. |
| Scripts | `scripts/` is outside the coverage source; the Contract docs and Diagrams rows hold its tests. |
| Contract docs | `tests/test_check_docs.py` runs `scripts/check_docs.py` against the repository. |
| Diagrams | `tests/test_render_diagrams.py` runs `scripts/render_diagrams.py --check` against the repository → [SETUP.md](SETUP.md#diagrams). |
| Package contracts | `tests/test_package.py` → [Package contracts](#package-contracts). |

## Required coverage

| Area | Required assertion |
| -- | -- |
| CLI | Command dispatch and exit-message mapping for every group. |
| Option precedence | Flag over variable over default; a switch's `--no-` form overrides its variable; an empty variable counts as unset. |
| Option failures | An invalid variable or one outside the choices → usage error naming it (Usage); a required option resolves from its variable or → usage error naming both (Usage). |
| Secrets | A secret resolves from its variable and has no flag; no secret value appears in `--help`; a stand-in `zstd` and `gpg` on `PATH` see no `DEBKIT_*` or `TXSTORE_*` variable → [CONFIG.md](CONFIG.md#secrets). |
| Space in URL credentials | A deb source whose credentials hold a raw space is refused, by a history command too, and no part of them reaches the message or a log line → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Query in a URL | A deb source whose URL field holds a query is refused, and no part of the query, nor of a tail a raw space splits off it, reaches the message or a log line → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Logging | Plain and JSON lines; the DEBUG format, the quiet third-party loggers, the message and traceback caps, control- and format-character escaping of messages and tracebacks, the exception hooks, and the per-walk line cap → [STYLE.md](STYLE.md#logging). |
| Escape table | A scan of every code point fails when the running Python's Unicode adds or retires a format (Cf) or separator (Zl, Zp) character → [STYLE.md](STYLE.md#logging). |
| Actions | Orchestration, argument combinations, and error propagation. |
| Action output | `emit()` builds only the selected report; each command's JSON report is pinned byte for byte → [CONFIG.md](CONFIG.md#output-flag). |
| Action transactions | Begin and commit on success, discard on failure, and no-op on a non-transactional storage. |
| Action retention | The retention policy built by `Action.__init__` reaches `maybe_transaction` through `recorded_write()`. |
| Transaction outcome | Each row of [STORAGE.md](STORAGE.md#transaction-outcome) leaves its note, or none, and the CLI reports it → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). |
| Storage construction | A bare path becomes an absolute `fs://` URL; the resolved flags reach `make_storage` → [VALIDATION.md](VALIDATION.md#storage-urls), [STORAGE.md](STORAGE.md#construction). |
| Storage redirects | The redirect policy reaches `make_storage` for each repository in its Redirect scope and for no other storage; none with a skip switch → [STORAGE.md](STORAGE.md#construction). |
| Redirect switch conflict | Each skip switch with `--allow-redirects`, as flag or variable → usage error (Usage) → [CRYPTO.md](CRYPTO.md#verification-switches). |
| History commands | `log`, `revert`, and `prune` output in brief and JSON, dry run, the guards → [STORAGE.md](STORAGE.md#history-commands). |
| Repo classes | Parse and serialize round-trips, mutation invariants, checksum decisions, sync/diff behavior; the `Sources` expansion into one record per payload file and its refusal to write. |
| Sync index set | A selected Release-listed index present at the source is copied, one absent there is skipped, and a held copy of the absent one is not deleted → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync deletion | On a real target root, a sync deletes exactly the dropped paths the target's indices named, and keeps unrelated files, a flat or componented neighbour, and a nested dist → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync unselected index | An index the selection leaves out is kept by a sync, whether the source lists the same bytes or no longer lists it, or a dropped stanza named it, and purged by `check --fix` → [VALIDATION.md](VALIDATION.md#index-selection). |
| Undeclared architecture | An index of an architecture `Architectures` omits is mirrored by a sync and kept by `check --fix` together with its payloads, `Contents`, and dep11 files when selected, and left out or purged together with them when not → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync deletion of a stale index | An index the selection leaves out, by architecture or exclude glob, is deleted once the source lists other bytes for it, also with `--indices-only` or `--skip-verify`; the mirror then loads with every architecture, and `check --fix` passes → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync payload of an unselected index | On a real root, a sync keeps a dropped payload while an unselected index it keeps lists it, of another architecture, `source`, or another component, and `check` with both selected passes; a flat layout keeps none that way → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync payload of a lost index | A sync deletes that payload when the unselected index changed, does not load, is no longer listed by the source, or is not held, the last without a warning, and leaves one an earlier sync kept → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync payload of a replaced index | A sync deletes a payload that only its target's old copy of a selected index it does not parse, as a `binary-all` apt ignores, lists → [VALIDATION.md](VALIDATION.md#index-selection). |
| `binary-all` index | A sync copies a package only a `binary-all` index apt reads lists, repairs a mirror that lacks it, and deletes it once dropped; one apt ignores brings no package; a Release without an `Architectures` token counts as read → [VALIDATION.md](VALIDATION.md#architectures). |
| `binary-all` index not published | A sync whose source lists a `binary-all` index apt reads but does not publish it → `ComponentException` (Read) → [VALIDATION.md](VALIDATION.md#index-loading). |
| `binary-all` index, no declared architecture | A load without `--architectures` reads it only without an `Architectures` field and beside another listed binary index → [VALIDATION.md](VALIDATION.md#architectures). |
| `binary-all` index excluded | A sync that excludes a `binary-all` index still copies the packages only it lists, and `check --fix` deletes them as orphans of the mirror → [VALIDATION.md](VALIDATION.md#index-exclude-globs). |
| `all`-only repository | A repository whose `Architectures` lists only `all`, or `all` and `source`, syncs with an empty `--architectures` and with `all`, its mirror lists its packages, and no `insert` target is selected → [VALIDATION.md](VALIDATION.md#architectures). |
| `binary-all` index changes | `insert` leaves a `binary-all` index unchanged; `remove` drops a package from it and deletes the file → [VALIDATION.md](VALIDATION.md#architectures). |
| `binary-all` index unreadable | An unreadable `binary-all` index apt reads stops the load of `insert`, `remove`, and `check --fix` → `ComponentException` (Read) → [VALIDATION.md](VALIDATION.md#index-loading). |
| Insert of an undeclared architecture | The Release then declares it, in any component and in a flat layout, keeping its other tokens, and `remove` finds the package; one without the field, or with an empty one, still declares none, and its other indices stay read → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Sync unselected index failure | Storage failing to read an unselected index a sync keeps → `StorageException` (Generic), and the payload stays → [VALIDATION.md](VALIDATION.md#index-loading). |
| Sync read of an unselected index | A sync reads no such index without a held payload to delete, none further once those read list every such payload, and never a form it deletes → [VALIDATION.md](VALIDATION.md#index-selection). |
| Stale index check | An unselected index the target's Release does not settle is deleted by its held bytes, after a target reset or when the source lists it again, and kept when they already match, as after the sync of a nested dist → [VALIDATION.md](VALIDATION.md#index-selection). |
| Stale index limits | A held file at an unsafe key the source lists, or either Release lists beside a parsed index, is kept, and an unselected index listed with MD5 alone is deleted unread → [VALIDATION.md](VALIDATION.md#index-selection). |
| Payload file names | A sync leaves a held file that a `Packages` or `Sources` stanza names under no package file name untouched, with `--verify-existing` and after the stanza is gone → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Flat index names | In a flat layout, in a directory and at the root, a sync leaves untouched a held file its `Release` lists under no index name, or an index name with another suffix, with `--indices-only`, after the entry is gone, and beside an index only the target parsed → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Flat listed index | In a flat layout, in a directory and at the root, a sync mirrors a listed index and deletes it once dropped → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Flat listed file, check | For a file its `Release` lists under no index name, `check --fix` deletes it in a flat repository in a directory and keeps it in one at the storage root; in both it keeps a listed index → [VALIDATION.md](VALIDATION.md#purge-scope). |
| Flat listed package | In a flat layout, a package its `Release` lists too is copied, deleted once dropped, and deleted by `remove` → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Flat listed package digest | In a flat layout, a sync replaces a held package once its `Release` lists other bytes for it, or drops an entry its stanza disagrees with, and the stanza stays the same; it reads no digest of one whose records agree → [VALIDATION.md](VALIDATION.md#index-selection). |
| Payload file names, remove and check | `remove` drops a stanza naming no package file and keeps the file, and `check` neither verifies such a file nor reports it missing, but reports a held one inside the purge scope as an orphan → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Sync dist | A source and target naming different dists, componented or flat, are refused with no target created → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Sync deletion of a parsed index | A parsed index goes with its payloads, in every form either Release lists, excluded or not, and with its per-arch `Release` and that file's signature, when only the target selects it; an excluded one both URLs select stays → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync deletion of a listed root file | A root Release file the source lists but does not publish is deleted → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync index turned payload | A path that turns from a listed index into a payload is kept → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync deletion of indices only | `--indices-only` deletes dropped indices, also beside a dist that does not load → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync skipped payload deletion | A payload inside the purge scope whose deletion a sync skipped stays until `check --fix` → [VALIDATION.md](VALIDATION.md#index-selection), [VALIDATION.md](VALIDATION.md#purge-scope). |
| Sync skipped payload replacement | A payload the source changed under the same path keeps its old bytes after `--indices-only`; a plain sync then replaces one of another size, and only `--verify-existing` one of the same size → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync held payload size | On a real root with current indices, a sync copies a held payload of another size alone, and the next copies nothing → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync held payload size in a shared root | A held payload of another size that another dist pins, or beside a dist that does not load, fails the run before any transfer → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync held payload size record | The root `Release` entry of a package, not its stanza, gives the size compared, on a flat root → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync source size turned wrong | On a real root, a mirrored payload whose source `Size` turns too large or too small is neither copied nor fails the run → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync payload rewritten in place | On a real root, a mirrored payload of another size is copied though its digest metadata still matches → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync overstated source size | On a real root, a held payload of an overstated `Size` without digest metadata is copied once → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync understated source size | On a real root, a held payload of an understated `Size` without digest metadata fails the run; `--verify-existing` settles one with the source's bytes, and fails on older ones → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync wrong source size in a shared root | Beside a dist that does not load, a held payload of a wrong source `Size` with the source's bytes is kept without a copy → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync payload linked out of the root | The sync fails before any transfer and leaves the link and the file outside untouched → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync held payload size exemptions | Each case of the held payload size not compared row → [VALIDATION.md](VALIDATION.md#index-selection) copies nothing for the size. |
| Sync index filters | The component, architecture, unselected-architecture-directory, and exclude-glob filters each drop an entry; the exclude glob reaches a component-discovered index while the root Release files survive it. |
| Sync source indices | Source indices follow the `source` selection, and an index directory nothing parses is dropped. |
| Sync index safety | An unsafe Release-listed path is dropped and logged; the source is never listed or probed. |
| Sync index publication | An unproven index the source lacks is skipped at transfer, logged at debug, while a proven one fails the run → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync index not served intact | The refused, not-served-intact, and other-failures rules for an absent entry → [VALIDATION.md](VALIDATION.md#index-selection) are each asserted, damaged bytes also on a real tree; a proven index under the same faults fails the run. |
| Load of refused files | On real trees, a source that refuses every missing file gives the same mirror as one that lacks them, for each root file, an index form, and a per-arch `Release` a load can go on without → [VALIDATION.md](VALIDATION.md#index-loading), [CRYPTO.md](CRYPTO.md#gpg). |
| Load of refused files, failure | A refused file the load needs fails the run with the refusal and leaves the target unchanged; any other status still fails it → [VALIDATION.md](VALIDATION.md#index-loading), [CRYPTO.md](CRYPTO.md#gpg). |
| Sync flat layouts | The flat layouts round-trip their prefix through `release_key`. |
| Sync index copying | An index whose target digests match is skipped, and a stale one is recopied. |
| Sync root Release copy | The root Release files are written as the bytes their load fetched, whatever a later fetch would return, with digests verified or not, and only when both signed forms agree → [CRYPTO.md](CRYPTO.md#verification-order). |
| Sync root Release key | A transfer planned by hand for a file outside the layout that shares a root file's Release key fetches it, never writes the root file's bytes, and with digests verified refuses it → [CRYPTO.md](CRYPTO.md#verification-order). |
| Sync forced indices | A source Release hash change forces indices with no package diff. |
| Sync new signature | When only a signature file is replaced, only the root files are copied, with digests verified or not, even when the source stopped serving a held index, and the next sync copies nothing. |
| Sync signature replaced mid-sync | A signature file replaced after the load by one that still verifies does not fail the sync and waits for the next one. |
| Sync failed re-read | A source that no longer loads after a pass fails the run → [VALIDATION.md](VALIDATION.md#index-selection) and leaves a transactional target unchanged → [STORAGE.md](STORAGE.md#transaction-outcome). |
| Sync dropped root file | A root Release file the source drops is deleted; when the kept root files are unchanged, neither that sync nor the next copies anything → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync dropped root file, reset target | A root Release file the source does not publish is deleted from a target reset as corrupt too → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync index ownership | A stanza naming a Release-listed index is neither copied nor removed as a package, whichever side holds it → [VALIDATION.md](VALIDATION.md#index-selection). |
| Payload a per-arch Release lists | On real trees, an own-tree package only a per-arch `Release` lists is mirrored, reported missing by `check`, copied by the next sync, kept by `check --fix`, and deleted by `remove` or once the source drops it → [VALIDATION.md](VALIDATION.md#index-selection). |
| Payload a per-arch Release lists, digest | Its stanza verifies such a package, whatever digest that `Release` records → [CRYPTO.md](CRYPTO.md#verification-order). |
| Payload the root Release lists | On real trees, an own-tree package the root `Release` lists too, inside and outside a component, is mirrored whatever the exclude globs, reported missing by `check`, copied by the next sync, kept by `check --fix`, and deleted by `remove` or once the source drops it → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Payload the root Release lists, indices only | On real trees, `--indices-only` refreshes the indices, copies no such package the mirror lacks, and leaves a held one unchanged → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Payload the root Release lists, entry | In both layouts, the saved root `Release` lists a package no more once `remove` deletes it; in a componented one, it still lists one `remove` keeps → [VALIDATION.md](VALIDATION.md#index-selection). |
| Payload the root Release lists, broken | A sync whose source lacks such a package → `RepoSyncException` (Sync), or serves other bytes → `ChecksumException` (Distrustful); either keeps the held version → [CRYPTO.md](CRYPTO.md#verification-failures). |
| Payload the root Release lists, digest | The root `Release` digest, not the stanza's or a per-arch `Release`'s, verifies such a package and replaces a held one → [CRYPTO.md](CRYPTO.md#verification-order). |
| Package file only the root Release lists | One no stanza names is not mirrored, with a warning; a held one is kept by a sync whose source lists other bytes, reported by `check` as an orphan, and deleted by `check --fix` → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Payload spelled like an index key | A payload at the storage root whose path reads like a listed key is copied, kept by `check --fix`, and deleted once dropped → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync root file ownership | In a flat layout, in a directory and at the root, a stanza naming a root Release file neither copies nor deletes it, whichever side holds the stanza, and one the source does not publish is deleted → [VALIDATION.md](VALIDATION.md#index-selection). |
| Check root file ownership | `check` does not report missing a root Release file that a flat stanza names and the repository does not publish → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync index Release skip | The Release-block skip with its metadata fallback → [VALIDATION.md](VALIDATION.md#index-selection) is asserted from both sides. |
| Sync index recovery | The unpublished-entry, absent-entry, and unloaded-target rules → [VALIDATION.md](VALIDATION.md#index-selection) are each asserted, an absent index recovering with nothing else to sync. |
| Sync shared root keep | On a real target root holding another dist, a sync and `check --fix` keep its tree and the payloads it lists → [VALIDATION.md](VALIDATION.md#index-selection). |
| Check outside the purge scope | On real roots, `check` and `check --fix` of each layout report and delete nothing outside the scope, beside a flat repository, a componented dist, and unrelated files, as a source tarball → [VALIDATION.md](VALIDATION.md#purge-scope). |
| Check flat repositories sharing `pool/` | On a real root, `check` and `check --fix` of a flat repository neither report nor delete a package another one lists in `pool/` → [VALIDATION.md](VALIDATION.md#purge-scope). |
| Check orphan in the purge scope | On real roots, `check` reports, by name, and `check --fix` purges an orphan inside the scope of each layout → [VALIDATION.md](VALIDATION.md#purge-scope). |
| Check payload outside the scope | On a real root, `check` fails a corrupt package that a flat repository lists in `pool/`, outside its purge scope, and `check --fix` deletes it → [VALIDATION.md](VALIDATION.md#purge-scope), [CRYPTO.md](CRYPTO.md#verification-failures). |
| Sync own-tree payloads | On a real target root, a sync mirrors the payloads a source keeps under its own `dists/<dist>/` and keeps the target's, `check --fix` deletes none, and a sync deletes a dropped package's payload → [VALIDATION.md](VALIDATION.md#filename-safety), [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync shared root rules | The shared-root corrupt-payload, payload-replace (each refusal cause), held-bytes, and unknown rules → [VALIDATION.md](VALIDATION.md#index-selection) are each asserted on a real target root, success and failure. |
| Sync differing source records in a shared root | On a real root, with source indices that record one payload differently, in either order, a payload another dist pins is kept when its bytes match one record; matching none fails the run before any transfer, also when only one record changed → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync MD5-only source records in a shared root | On a real root, a source record with MD5 alone, in either order, does not block the overwrite of a payload another dist pins when the other record agrees; with MD5 alone in every record, the run fails before any transfer → [VALIDATION.md](VALIDATION.md#index-selection). |
| Sync shared root deletion | A sync deletes only in the own tree while another dist's index is corrupt, zero bytes, or missing, its only Release form is malformed, or its name is not safe; an absent index under an invalid architecture directory holds nothing back, a held one still claims → [VALIDATION.md](VALIDATION.md#index-selection). |
| Insert pool object refusal | On a real root, an insert whose pool key another dist, or another arch's upload of the same file name, holds with different bytes is refused and leaves the held bytes → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Insert pool object pass | Identical bytes into another dist pass, and so does a re-insert after `check --fix` deleted a corrupt object no index records → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Insert pool object record | At a flat storage root whose `Release` lists the pool key with other bytes, a package inserted where no index names the key, or where the index already lists the same package, passes `check` → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Insert pool object record, after remove | At such a root, a package inserted after `remove`, which drops the entry itself, passes `check` → [VALIDATION.md](VALIDATION.md#index-selection). |
| Insert pool object record, same bytes | At a flat storage root whose `Release` lists the pool key with the same bytes, an identical insert saves nothing → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Insert pool object record, other file | In a flat layout in a directory, an insert keeps the `Release` entry whose key reads like its pool key but names a file in that directory → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Insert unloaded index | On a real root, componented and flat, `insert` keeps the packages of a held index its load left out, by component or by architecture → [VALIDATION.md](VALIDATION.md#index-loading). |
| Insert missing index | An `insert` still starts an index its load left out that is missing → [VALIDATION.md](VALIDATION.md#index-loading). |
| Insert unloaded index diff | An `insert` into a held index its load left out reports only the new package, and an identical package saves nothing → [VALIDATION.md](VALIDATION.md#index-loading). |
| Insert unloaded index failure | An `insert` into a held index its load left out that does not decode, fails its digest, or has no readable form stops before the transfer of that package and leaves it unchanged → [VALIDATION.md](VALIDATION.md#index-loading). |
| Unsupported index form | On a real root, `insert`, `remove`, and `check --fix` fail and change nothing while a selected index is held only as `Packages.zst`; `check` without `--fix` skips it → [VALIDATION.md](VALIDATION.md#index-loading). |
| Check without an architecture | On a real root whose `Architectures` holds no valid token, with none selected, `check --fix` fails and deletes nothing, and `check` reports the packages as orphans → [VALIDATION.md](VALIDATION.md#architectures). |
| Check unreadable Sources | On a real root with `source` selected, `check --fix` fails and changes nothing while the `Sources` index is held only as `Sources.zst` or does not decode; `check` without `--fix` skips it → [VALIDATION.md](VALIDATION.md#index-loading). |
| Write index forms | On a real root, componented and flat, no Release entry describes the old content of an index a save changed, and other indices keep their entries → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Write uncompressed form | A loaded index's listed uncompressed form not held is refreshed and not written; a started index writes it → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Package named like an index form | In both layouts, a listed package named like a form of an index does not count as that index; a save keeps its Release entry → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Package named like an index form, remove | On a real root, such a package listed in the own dist does not stop a `remove`, and one listed in another dist holds back no deletion → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Write other forms, loaded index | A save of a loaded index unlists a held `.zst` and an `.xz` not held → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Write other forms, started index | A save starting an index unlists a listed `.zst` and `.xz`, neither held → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| Remove shared root | On a real root holding another dist, `remove` keeps a payload it lists, deletes one only the own dist lists, and keeps every payload while its index is missing → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove shared payload | On a real root, `remove` keeps a payload another loaded index still lists, `check` then finds nothing missing, and removing the last stanza deletes it → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove unselected index | On a real componented root, `remove` keeps a payload listed by an own index of an unselected component, a nested one, an undeclared architecture, or `source`, and deletes it while that index is absent → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove unreadable index | On a real componented root, `remove` deletes nothing while a held index, unselected or skipped by its load, does not decode, fails its digest, or has no readable form, and still drops a stanza whose payload a loaded index lists → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove without a listing | On a real componented root whose storage cannot list, `remove` keeps an own-tree payload a held unloaded index lists, and deletes nothing while that index is absent → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove flat listing | In a flat layout, `remove` never lists the storage, and a componented index the Release lists keeps no payload → [VALIDATION.md](VALIDATION.md#index-selection). |
| Remove index ownership | In a flat layout, in a directory and at the root, `remove` drops a stanza naming a root Release file, held or not, or a Release-listed index, and keeps the file → [VALIDATION.md](VALIDATION.md#index-selection). |
| Validation | Every documented boundary rule, success and failure. |
| Crypto GPG | GPG verify and sign paths and the skip-verify branches. |
| Crypto root signatures | A root Release load fails on an `InRelease` that does not verify, with and without a good `Release.gpg`, and on a `Release.gpg` that does not verify beside a good `InRelease` → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto signature armor | Each armor decoding rule, success and failure, and the exact text and signature gpg gets → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto real gpg | `tests/test_gnupg_real.py` on throwaway homes from `tests/helpers/gpg.py`: clearsigned and detached, tampered data, right and wrong passphrase, and the message framing `GnuPG.verify` refuses. |
| Crypto signed text | Each rule on text gpg may verify only in part, success and failure; with real gpg, the last byte of the longest accepted line is signed, and text it would leave unsigned beside a good signature is refused in a `Release` and an `InRelease` → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto signing text | Text `verify` would refuse as partly verified is refused before gpg signs it, and the save writes no signature; a line gpg's escaping takes over the limit is refused, and the longest that stays within it verifies → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto signature check memory | Checking the signature of a file of many short lines takes memory that stays a small multiple of its size: headers, body, armor, and the lines after the signature → [STYLE.md](STYLE.md#performance). |
| Crypto status lines | A status line on stderr, or behind a line end other than `\n`, is ignored; with real gpg, a signature by an unknown key whose user ID holds a `GOODSIG` line is refused as a `Release.gpg` and in an `InRelease` → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto real gpg keyring | A signer outside the keyring, and a home whose `gpg.conf` would retrieve or import its key or add a keyring holding it. |
| Crypto real gpg envelopes | An `InRelease` holding a detached signature or no armor checksum, which gpg can refuse inline, verifies with and without `Release.gpg` → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto real gpg refusals | An `InRelease` signed outside the keyring beside a good `Release.gpg`, with an old signature, with a junk armor line gpg skips, or with a second armor in the first is refused → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto real gpg large text | An unreadable signature of a text larger than a pipe holds is refused, as a `Release.gpg` and in an `InRelease` → [CRYPTO.md](CRYPTO.md#gpg). |
| Crypto checksums | The checksum source order `Repo.verify_checksum` walks; hash-block parsing and `HexDigests` in `repo/hashes.py`. |
| Crypto freshness | Each Release freshness rule. |

## Package contracts

`tests/test_package.py` walks `src/debkit` with `ast` rather than importing it.

| Area | Required assertion |
| -- | -- |
| Version | `debkit.__version__` equals the installed distribution version. |
| Runtime dependencies | Runtime imports are the standard library or the declared dependencies, and `pyproject.toml` declares exactly those → [STRUCTURE.md](STRUCTURE.md#dependencies). |
| Environment | Only `_env` reads `os.environ` → [CONFIG.md](CONFIG.md#resolution). |
| txstore boundary | Every txstore import is the façade and names a member of `txstore.__all__`. |
| Import directions | Each leaf imports only its row, `repo` and `action` never import upward, no import is deferred, and only `cli` calls `sys.exit`. |
| Source distribution | The sdist `include` in `pyproject.toml` lists the build-constraints file `make build` reads → [SETUP.md](SETUP.md#dependency-policy). |

## File layout

One file per source module or contract surface, named `test_<module>.py`. The entry shim
(`__main__.py`) and the version-only `__init__.py` carry no test file. Files that cover a contract
surface rather than a single module:

| File | Covers |
| -- | -- |
| `test_cli_main.py` | CLI dispatch and exit groups. |
| `test_argparser.py` | Parser, every subcommand, and option resolution through `_options`. |
| `test_package.py` | Package contracts → [Package contracts](#package-contracts). |
| `test_repo_package.py` | `repo/package.py`. |
| `test_hashes.py` | `repo/hashes.py`: hash-block parsing and `HexDigests`. |
| `test_repo_rw.py` | `repo/repo_rw.py`, and `repo/shared_root.py`, whose claims `RepoRW` exposes. |
| `test_logging.py` | `_logging.py`, and the escaping of `_escape.py` through plain and JSON log lines. |
| `test_action_history.py` | `log` / `revert` / `prune` wiring: brief and JSON output, dry run, guards. |
| `test_check_docs.py` | Contract-doc checker, loaded from `scripts/check_docs.py` by path. |
| `test_render_diagrams.py` | Diagram renderer and freshness check, loaded from `scripts/render_diagrams.py` by path. |

## Maintenance

For each change: update the owning contract, add the narrowest test that can falsify the change
(success and failure), then update only the distinct assertion here. Extend an existing file when
the behavior belongs to that module; add a file only for a new contract surface. Prefer
representative cases over encyclopedic matrices, and never copy payloads, field limits, or error
explanations from the owning contract.

A failing escape-table scan is a deliberate gate: update `_escape._FORMAT_ESCAPES` and its version
note; never skip it.
