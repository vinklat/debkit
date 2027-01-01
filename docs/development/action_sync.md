# ActionSync.sync behavior

Explains how [`ActionSync.sync`](../../src/debkit/action/action_sync.py) mirrors a Debian repository
from a `RepoSync` source into a `RepoRW` target inside one transaction, so a transaction-capable
target commits every change or discards them all. Rules are owned by
[STYLE.md](../../STYLE.md#layers) (action layer), [CONFIG.md](../../CONFIG.md#sync) (flags),
[VALIDATION.md](../../VALIDATION.md#debian-source-strings) (source and target dist),
[VALIDATION.md](../../VALIDATION.md#index-selection) (what a sync copies and deletes),
[CRYPTO.md](../../CRYPTO.md#release-freshness) (source Release freshness),
[VALIDATION.md](../../VALIDATION.md#field-names) (`Date` and `Valid-Until` names compared),
[CRYPTO.md](../../CRYPTO.md#verification-failures) (checksum abort),
[VALIDATION.md](../../VALIDATION.md#object-sizes) (transfer size caps),
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) (exit groups),
[STYLE.md](../../STYLE.md#logging) (capped warnings), [STORAGE.md](../../STORAGE.md#construction)
(redirect scope), [STORAGE.md](../../STORAGE.md#transactions) (transaction behavior), and
[STORAGE.md](../../STORAGE.md#transaction-outcome) (failed-write notes). The user-facing walkthrough
is in [examples.md](../guides/examples.md#mirror-a-repository).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| Retry loop | `action/action_sync.py` | `ActionSync.sync` runs `_sync_until_settled` inside `recorded_write` (wraps `maybe_transaction`), at most `MAX_UPDATED_REPO_RETRIES` passes |
| Plan and copy | `repo/repo_sync.py` | `RepoSync.build_sync_lists()` plans; `RepoSync.sync()` copies each object through `_transfer_file()` |
| Transfer cap | `repo/__init__.py`, `repo/hashes.py`, `repo/repo_sync.py` | `Repo.max_recorded_size()` sets `max_size`; `RepoSync._transfer_file` refuses past it via `refuse_past_recorded_size()` → [VALIDATION.md](../../VALIDATION.md#object-sizes) |
| Held payload size | `repo/repo_rw.py`, `repo/repo_sync.py`, `repo/__init__.py`, `repo/hashes.py` | `RepoRW.held_sizes()` lists the target; `RepoSync._resized_payloads()` picks the payloads `Repo.size_contradicted()` rules out via `contradicts_size()` → [VALIDATION.md](../../VALIDATION.md#index-selection) |
| Target writes | `repo/repo_rw.py` | `RepoRW.transfer_from()` passes `max_size` to the copy; `RepoRW.write_loaded()` writes a root Release file from the bytes its load kept; `RepoRW.delete()` drops an object whose digests mismatch |

## Activity diagram

![Activity diagram](diagrams/action-sync-activity.svg)

## Sequence diagram

![Sequence diagram](diagrams/action-sync-sequence.svg)

## Details that matter

- The source and target must name the same dist, with components in both URLs or in neither →
  [VALIDATION.md](../../VALIDATION.md#debian-source-strings). Objects keep their source path, so the
  target's own indices would otherwise read as dropped and be deleted. `ActionSync` compares the
  root `Release` paths before it opens a storage, so a refused run creates no target.
- `maybe_transaction` holds `history_lock` for the whole body, bulk transfers included, so a
  concurrent writer on the same root waits and — on S3 — fails after txstore's lock acquire timeout
  → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#locking), exiting
  through the Lock group → [STORAGE.md](../../STORAGE.md#storage-errors). A malformed
  `.transactions.json` aborts the run before `transaction_begin` →
  [STORAGE.md](../../STORAGE.md#transactions).
- The target is loaded inside that body, so a peer that commits while this run waits for the lock is
  what every pass plans, floors, and reports against. `--verify-existing` checks that same load
  before the first pass → [CRYPTO.md](../../CRYPTO.md#verification-failures); its deletions are
  recorded with the sync → [STORAGE.md](../../STORAGE.md#transactions), and the failures it did not
  delete, which is all of them with `--indices-only`, are counted in a warning.
- The source repository is re-read after each pass until its `Release` content hash is stable, so a
  source whose content changes during the mirror is synced again rather than left inconsistent; a
  signature replaced alone by one that still verifies is left to the next sync. A source that no
  longer loads, as when its only signature is removed with GPG verification on, fails the run. After
  `MAX_UPDATED_REPO_RETRIES` passes the run stops re-reading, logs a warning, and commits the last
  pass, which matches the Release it loaded → [VALIDATION.md](../../VALIDATION.md#index-selection).
- With GPG verification on, each pass checks the source Release against the loaded target Release
  before building its lists, so an expired or older source fails the run instead of deleting newer
  target objects. Each check floors on the `Date` `_load_target` reads before any reset, so a target
  reset as corrupt keeps the `Date` its Release carried. A later pass also checks against the target
  as the run found it; a failure there discards what earlier passes staged.
  `--allow-release-rollback` skips the check and warns once →
  [CRYPTO.md](../../CRYPTO.md#release-freshness).
- A `ChecksumException` from `RepoSync.sync` aborts the whole retry loop and every staged footmark
  is discarded, so no partial commit is produced. A digest mismatch also deletes the mismatching
  target object → [CRYPTO.md](../../CRYPTO.md#verification-failures); with digests checked, a
  transfer past its recorded `Size` stops without leaving one, and is not retried; when a cap
  applies → [VALIDATION.md](../../VALIDATION.md#object-sizes). An unproven index raises on neither
  and is skipped → [VALIDATION.md](../../VALIDATION.md#index-selection).
- Current target indices leave the package diff empty, so the diff alone never finds an outdated
  package beside them. Planning therefore also compares the sizes the target listing returns, which
  needs no read of a payload → [VALIDATION.md](../../VALIDATION.md#index-selection).
- A payload that several source indices list with different digests is planned against the digests
  of the first package the diff copies for it (added before updated), or of its first source index
  when the diff names none; when the root `Release` digest decides instead →
  [VALIDATION.md](../../VALIDATION.md#index-selection). Only the overwrite of a held payload beside
  another dist is checked against every record with a SHA digest, since the transfer accepts bytes
  that match any of them. Planning warns once per payload in each pass when the packages it reads
  disagree, which a payload the diff does not name never shows, capped at `LINES_MAX` lines and then
  counted → [STYLE.md](../../STYLE.md#logging).
- Corrupted target indices reset the target, and the sync proceeds →
  [CRYPTO.md](../../CRYPTO.md#verification-failures).
- A target with neither `Release` nor `InRelease` is synced as empty; any other read failure stops
  the run → [EXCEPTIONS.md](../../EXCEPTIONS.md#orchestration-vs-repo-semantics).
- A later pass reloads the target inside the transaction, so it plans against what the previous pass
  staged. The printed package counts compare against a copy of the target taken before the first
  pass.
- A write that fails inside its transaction ends with a note on what it left on the target, and a
  closed one logs `Transaction closed.` → [STORAGE.md](../../STORAGE.md#transaction-outcome).
- A non-transactional target skips begin, commit, and discard; atomicity on a failing backend is
  best-effort → [STORAGE.md](../../STORAGE.md#transactions).
- Which index files `build_sync_lists` copies is decided from the root Release digest block →
  [repo_sync_indices.md](repo_sync_indices.md).
- Which of its storages follow redirects → [STORAGE.md](../../STORAGE.md#construction) (Redirect
  scope).
- Exit groups: `RepoSyncException` is Sync; a digest mismatch and a source Release that fails
  freshness checks are Distrustful → [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups). A refused
  redirect exits through its read path's group, and a transfer whose redirect is refused is retried
  first → [STORAGE.md](../../STORAGE.md#storage-errors).

## Testing notes

`tests/test_action_sync.py` covers the refusal of a target naming another dist, with no target
created, the retry loop, the re-read that fails the run when the source lost its only signature,
checksum abort, the per-pass freshness check and its skips, a target `Date` floor read in any case,
transaction wiring, `--verify-existing`, the refusal of a payload and a loaded index past their
recorded `Size`, a held payload of another size, and the skip of a damaged unproven index, each on a
real tree; `tests/test_release.py` covers each freshness rule, with `Date` and `Valid-Until` read in
any case; `tests/test_repo_sync.py` covers list building and transfer, including the recorded-`Size`
cap and its refusal without retry, a held payload of another size, and the capped warnings for
payloads whose source digests disagree; `tests/test_repo.py` covers `max_recorded_size` and
`size_contradicted`; `tests/test_hashes.py` covers `contradicts_size`; `tests/test_repo_rw.py`
covers `held_sizes` and `write_loaded`, its storage failure included; `tests/test_action_sync.py`
also covers that the source follows redirects and the sync target never does; `tests/test_action.py`
covers the note `recorded_write` leaves for each transaction outcome and the `Transaction closed.`
log; `tests/test_action_sync.py` covers a `check --fix` that commits and still fails;
`tests/test_cli_main.py` covers how the CLI reports the notes and the Lock group a lock timeout
exits through → [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); required coverage →
[TESTING.md](../../TESTING.md#required-coverage).

## Related contracts

- [STYLE.md](../../STYLE.md#layers), [CONFIG.md](../../CONFIG.md#sync),
  [VALIDATION.md](../../VALIDATION.md#debian-source-strings),
  [VALIDATION.md](../../VALIDATION.md#index-selection),
  [CRYPTO.md](../../CRYPTO.md#release-freshness), [VALIDATION.md](../../VALIDATION.md#field-names),
  [CRYPTO.md](../../CRYPTO.md#verification-failures),
  [VALIDATION.md](../../VALIDATION.md#object-sizes),
  [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups), [STYLE.md](../../STYLE.md#logging),
  [STORAGE.md](../../STORAGE.md#construction), [STORAGE.md](../../STORAGE.md#transactions),
  [STORAGE.md](../../STORAGE.md#transaction-outcome), [STORAGE.md](../../STORAGE.md#storage-errors).
- Sibling pages: [repo_sync_indices.md](repo_sync_indices.md),
  [action_pkg_insert.md](action_pkg_insert.md), [action_pkg_remove.md](action_pkg_remove.md),
  [txstore class map](https://github.com/vinklat/txstore/blob/v0.1.9/docs/development/class.md).
