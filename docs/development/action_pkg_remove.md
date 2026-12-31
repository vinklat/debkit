# ActionRemove.remove behavior

Explains how [`ActionRemove.remove`](../../src/debkit/action/action_pkg.py) removes the packages
whose fields match a JSON regex map such as `{"Package": "hello", "Version": "1.0"}`: the parsed
pattern is applied in memory by `RepoRW.remove_pkg`, and the payload deletes and index rewrite run
inside one transaction. Rules are owned by [STYLE.md](../../STYLE.md#layers) (action layer),
[CONFIG.md](../../CONFIG.md#remove) (flags),
[VALIDATION.md](../../VALIDATION.md#package-pattern-matching) (pattern rules),
[VALIDATION.md](../../VALIDATION.md#field-names) (field names compared),
[VALIDATION.md](../../VALIDATION.md#index-loading) (which index files load),
[VALIDATION.md](../../VALIDATION.md#architectures) (which architectures load, `binary-all`
included), [VALIDATION.md](../../VALIDATION.md#repository-index-paths) (index forms a save writes),
[VALIDATION.md](../../VALIDATION.md#index-selection) (which payloads are deleted),
[VALIDATION.md](../../VALIDATION.md#filename-safety) (which file names are payloads),
[EXCEPTIONS.md](../../EXCEPTIONS.md#orchestration-vs-repo-semantics) (no-match semantics),
[STORAGE.md](../../STORAGE.md#construction) (redirect scope, missing target),
[STORAGE.md](../../STORAGE.md#transactions) (transaction behavior), and
[STORAGE.md](../../STORAGE.md#transaction-outcome) (failed-write notes). The user-facing walkthrough
is in [examples.md](../guides/examples.md#remove-packages).

## Activity diagram

![Activity diagram](diagrams/action-pkg-remove-activity.svg)

## Sequence diagram

![Sequence diagram](diagrams/action-pkg-remove-sequence.svg)

## Details that matter

- `maybe_transaction` holds `history_lock` for the whole body, bulk transfers included, so a
  concurrent writer on the same root waits and — on S3 — fails after txstore's lock acquire timeout
  → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#locking), exiting
  through the Lock group → [STORAGE.md](../../STORAGE.md#storage-errors). A malformed
  `.transactions.json` aborts the run before `transaction_begin` →
  [STORAGE.md](../../STORAGE.md#transactions).
- The target is opened without `create_path`, so a missing directory or bucket is never created and
  fails at the history lock → [STORAGE.md](../../STORAGE.md#construction).
- The target is loaded and copied for the diff only after `history_lock` is granted, so a peer that
  commits while this run waits is read, not saved over →
  [STORAGE.md](../../STORAGE.md#transactions).
- The argument parser turns `--pkg-pattern` into compiled regexes, so a malformed pattern exits 2
  before the target is read → [VALIDATION.md](../../VALIDATION.md#package-pattern-matching).
- `Packages.remove` only drops matching entries from its in-memory index and returns their
  filenames; `RepoRW.remove_pkg` deletes each payload once, since several binary indices may list
  one `Architecture: all` package, and only when no index `remove` consults still lists it →
  [VALIDATION.md](../../VALIDATION.md#index-selection). The rewritten indices reach storage only
  through `target.save()`, and only when the diff is non-empty.
- `target.save()` leaves no root Release entry describing the old content of an index it changed: it
  may refresh or unlist the entry of a form it does not write, and an unlisted file stays in storage
  → [VALIDATION.md](../../VALIDATION.md#repository-index-paths).
- `Repo.load()` also loads the `binary-all` index of a component where apt reads it, so a match is
  dropped from it too → [VALIDATION.md](../../VALIDATION.md#architectures).
- The target URL may name fewer components than the Release lists, and `Architectures` fewer
  architectures. When no loaded index of a componented layout still lists a dropped payload,
  `RepoRW._unloaded_payloads()` loads every index storage holds that the first load left out or
  skipped, for what it lists, and never saves it; one that does not load discards the transaction. A
  flat layout consults only its loaded indices →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- Every dist of a componented root shares `pool/`, so in the same case `remove_pkg` also asks
  `RepoRW.shared_root()` which payloads another dist claims and deletes only what
  `SharedRoot.deletable()` allows. That loads every other dist, as a sync does, and shares one
  listing of the root with the check above → [VALIDATION.md](../../VALIDATION.md#index-selection).
- `Repo.only_payloads()` filters the paths of the dropped stanzas before the deletes; which paths
  are no payload → [VALIDATION.md](../../VALIDATION.md#index-selection) (listed indices),
  [VALIDATION.md](../../VALIDATION.md#filename-safety) (file names).
- `remove_pkg` also drops the root Release entry of each payload it deletes, through the
  `RepoRW._unlist()` an insert uses for an entry that records other bytes →
  [VALIDATION.md](../../VALIDATION.md#index-selection).
- An unlisted per-arch `Release` is never read, so it cannot stop a removal →
  [VALIDATION.md](../../VALIDATION.md#index-loading).
- Which of its storages follow redirects → [STORAGE.md](../../STORAGE.md#construction) (Redirect
  scope).
- No match is an orchestration failure, not a write failure →
  [EXCEPTIONS.md](../../EXCEPTIONS.md#orchestration-vs-repo-semantics).
- A write that fails inside its transaction ends with a note on what it left on the target, and a
  closed one logs `Transaction closed.` → [STORAGE.md](../../STORAGE.md#transaction-outcome).
- A non-transactional target skips begin, commit, and discard →
  [STORAGE.md](../../STORAGE.md#transactions); `remove` is rarely useful there because such backends
  cannot persist the rewritten indices.

## Testing notes

`tests/test_argtypes.py` covers pattern parsing, length, and compilation; `tests/test_action_pkg.py`
covers the no-match `ActionException`, a missing target left uncreated, the transaction wiring, a
peer's removal committed while the run waited for the lock, a removal that leaves an unlisted
per-arch `Release` untouched, with and without digest verification, one that leaves no Release entry
of the old index, and one discarded because an unselected component does not load;
`tests/test_packages.py` covers `Packages.remove()`, a pattern key in any case, and its
filename-safety check; `tests/test_repo_rw.py` removes an `all` payload from a real `StorageFS`,
drops a package from a `binary-all` index, keeps a payload another loaded or unloaded index still
lists, one another dist lists, an index a flat stanza names, and a file a stanza names that is no
package, deletes a package a flat `Release` lists too, entry included, deletes nothing while a held
index does not load, and lists no storage in a flat layout; `tests/test_action_sync.py` deletes a
package a componented root `Release` lists too, entry included, and keeps the entry of one an
unloaded index still lists; `tests/test_action.py` covers that only a target opened with a `GnuPG`
follows redirects, the note `recorded_write` leaves for each transaction outcome, and the
`Transaction closed.` log; `tests/test_cli_main.py` covers the dispatch without `create_path`, how
the CLI reports the notes and the Lock group a lock timeout exits through →
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); required coverage →
[TESTING.md](../../TESTING.md#required-coverage).

## Related contracts

- [STYLE.md](../../STYLE.md#layers), [CONFIG.md](../../CONFIG.md#remove),
  [VALIDATION.md](../../VALIDATION.md#package-pattern-matching),
  [VALIDATION.md](../../VALIDATION.md#field-names),
  [VALIDATION.md](../../VALIDATION.md#index-loading),
  [VALIDATION.md](../../VALIDATION.md#architectures),
  [VALIDATION.md](../../VALIDATION.md#repository-index-paths),
  [VALIDATION.md](../../VALIDATION.md#index-selection),
  [VALIDATION.md](../../VALIDATION.md#filename-safety),
  [EXCEPTIONS.md](../../EXCEPTIONS.md#orchestration-vs-repo-semantics),
  [STORAGE.md](../../STORAGE.md#construction), [STORAGE.md](../../STORAGE.md#transactions),
  [STORAGE.md](../../STORAGE.md#transaction-outcome), [STORAGE.md](../../STORAGE.md#storage-errors).
- Sibling pages: [action_pkg_insert.md](action_pkg_insert.md), [action_sync.md](action_sync.md),
  [repo_sync_indices.md](repo_sync_indices.md),
  [txstore class map](https://github.com/vinklat/txstore/blob/v0.1.9/docs/development/class.md).
