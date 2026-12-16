# ActionSync.sync behavior

Explains how [`ActionSync.sync`](../../src/debkit/action/action_sync.py) mirrors a Debian repository
from a `RepoSync` source into a `RepoRW` target inside one transaction, so a transaction-capable
target commits every change or discards them all. Rules are owned by
[STYLE.md](../../STYLE.md#layers) (action layer), [CONFIG.md](../../CONFIG.md#sync) (flags),
[CRYPTO.md](../../CRYPTO.md#release-freshness) (source Release freshness),
[CRYPTO.md](../../CRYPTO.md#verification-failures) (checksum abort),
[VALIDATION.md](../../VALIDATION.md#object-sizes) (transfer size caps),
[VALIDATION.md](../../VALIDATION.md#filename-safety) (refused index-tree keys),
[VALIDATION.md](../../VALIDATION.md#index-selection) (copy guards and deletion limit),
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) (exit groups),
[STYLE.md](../../STYLE.md#logging) (capped warnings), [STORAGE.md](../../STORAGE.md#construction)
(redirect scope), [STORAGE.md](../../STORAGE.md#transactions) (transaction behavior), and
[STORAGE.md](../../STORAGE.md#transaction-outcome) (failed-write notes). The user-facing walkthrough
is in [examples.md](../guides/examples.md#mirror-a-repository).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| Retry loop | `action/action_sync.py` | `ActionSync.sync` runs `_sync_until_settled` inside `recorded_write` (wraps `maybe_transaction`), at most `MAX_UPDATED_REPO_RETRIES` passes |
| Plan and copy | `repo/repo_sync.py` | `RepoSync.build_sync_lists()` plans, charging the run's `DeletionBudget`; `RepoSync.sync()` copies each object through `_transfer_file()` |
| Shared-root guards | `repo/shared_root.py` | `neighbour_trees()` for the tree-copy and index guards; `SharedRoot.deletable()` / `replaceable()` → [VALIDATION.md](../../VALIDATION.md#index-selection) |
| Transfer cap | `repo/__init__.py`, `repo/hashes.py`, `repo/repo_sync.py` | `Repo.max_recorded_size()` sets `max_size`; `RepoSync._transfer_file` refuses past it via `refuse_past_recorded_size()` → [VALIDATION.md](../../VALIDATION.md#object-sizes) |
| Target writes | `repo/repo_rw.py` | `RepoRW.transfer_from()` passes `max_size` to the copy; `RepoRW.delete()` drops an object whose digests mismatch |

## Activity diagram

![Activity diagram](diagrams/action-sync-activity.svg)

## Sequence diagram

![Sequence diagram](diagrams/action-sync-sequence.svg)

## Details that matter

- `maybe_transaction` holds `history_lock` for the whole body, bulk transfers included, so a
  concurrent writer on the same root waits and — on S3 — fails after txstore's lock acquire timeout
  → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.5/STORAGE.md#locking). A
  malformed `.transactions.json` aborts the run before `transaction_begin` →
  [STORAGE.md](../../STORAGE.md#transactions).
- The target is loaded inside that body, so a peer that commits while this run waits for the lock is
  what every pass plans, floors, and reports against. `--verify-existing` checks that same load
  after the source loads and before the first pass, keeping a key the source refuses →
  [CRYPTO.md](../../CRYPTO.md#verification-failures); its deletions are recorded with the sync →
  [STORAGE.md](../../STORAGE.md#transactions), and a failure it could not delete is logged as a
  warning.
- The source repository is re-read after each pass until its `Release` hash is stable, so a source
  that changes during the mirror is synced again rather than left inconsistent. After
  `MAX_UPDATED_REPO_RETRIES` passes the run stops re-reading, logs a warning, and commits the last
  pass, which matches the Release it loaded → [VALIDATION.md](../../VALIDATION.md#index-selection).
- With GPG verification on, each pass checks the source Release against the loaded target Release
  before building its lists, so an expired or older source fails the run instead of purging newer
  target objects. Each check floors on the `Date` `_load_target` reads before any reset, so a target
  reset as corrupt keeps the `Date` its Release carried. A later pass also checks against the target
  as the run found it; a failure there discards what earlier passes staged.
  `--allow-release-rollback` skips the check and warns once →
  [CRYPTO.md](../../CRYPTO.md#release-freshness).
- A `ChecksumException` from `RepoSync.sync` aborts the whole retry loop and every staged footmark
  is discarded, so no partial commit is produced. A digest mismatch also deletes the mismatching
  target object → [CRYPTO.md](../../CRYPTO.md#verification-failures); with digests checked, a
  transfer past its recorded `Size` stops without leaving one, and is not retried; when a cap
  applies → [VALIDATION.md](../../VALIDATION.md#object-sizes).
- A payload that several source indices list with different digests is copied against the digests of
  the first package the diff copies for it (added before updated); planning warns once per payload
  in each pass, capped at `LINES_MAX` lines and then counted → [STYLE.md](../../STYLE.md#logging).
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
- `build_sync_lists` raises `RepoSyncException` (Sync) for the unmirrorable-index rule →
  [VALIDATION.md](../../VALIDATION.md#filename-safety) and for the copy guards, the deletion limit,
  and the shared-root overwrite rule → [VALIDATION.md](../../VALIDATION.md#index-selection); one
  `DeletionBudget` spans the run's passes. Report contents →
  [VALIDATION.md](../../VALIDATION.md#filename-safety), capping →
  [STYLE.md](../../STYLE.md#logging).
- Which index files `build_sync_lists` copies is decided from the root Release digest block →
  [repo_sync_indices.md](repo_sync_indices.md).
- Which of its storages follow redirects → [STORAGE.md](../../STORAGE.md#construction) (Redirect
  scope).
- Exit groups: `RepoSyncException` is Sync; a digest mismatch and a source Release that fails
  freshness checks are Distrustful → [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups). A refused
  redirect exits through its read path's group, and a transfer whose redirect is refused is retried
  first → [STORAGE.md](../../STORAGE.md#storage-errors).

## Testing notes

`tests/test_action_sync.py` covers the retry loop, checksum abort, the per-pass freshness check and
its skips, transaction wiring, `--verify-existing`, and the refusal of a payload and an index past
their recorded `Size` on a real tree; `tests/test_release.py` covers each freshness rule;
`tests/test_repo_sync.py` covers list building and transfer, including the recorded-`Size` cap and
its refusal without retry, and the capped warnings for payloads whose source digests disagree;
`tests/test_repo.py` covers `max_recorded_size`; `tests/test_action_sync.py` also covers that the
source follows redirects and the sync target never does; `tests/test_action.py` covers the note
`recorded_write` leaves for each transaction outcome and the `Transaction closed.` log;
`tests/test_action_sync.py` covers a `check --fix` that commits and still fails, a copy into a
nested dist tree refused on a real tree, the deletion-limit refusal that leaves the target
unchanged, one `DeletionBudget` spanning every pass, and the `purged` and `refused` report;
`tests/test_repo_sync.py` covers `DeletionBudget` and its refusal in `build_sync_lists`, the
unmirrorable slot, and the copy, repair, and unlisted-target tree-copy refusals;
`tests/test_argparser.py` and `tests/test_argtypes.py` cover `--max-delete-percent`;
`tests/test_cli_main.py` covers how the CLI reports the notes →
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); required coverage →
[TESTING.md](../../TESTING.md#required-coverage).

## Related contracts

- [STYLE.md](../../STYLE.md#layers), [CONFIG.md](../../CONFIG.md#sync),
  [CRYPTO.md](../../CRYPTO.md#release-freshness),
  [CRYPTO.md](../../CRYPTO.md#verification-failures),
  [VALIDATION.md](../../VALIDATION.md#object-sizes),
  [VALIDATION.md](../../VALIDATION.md#filename-safety),
  [VALIDATION.md](../../VALIDATION.md#index-selection),
  [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups), [STYLE.md](../../STYLE.md#logging),
  [STORAGE.md](../../STORAGE.md#construction), [STORAGE.md](../../STORAGE.md#transactions),
  [STORAGE.md](../../STORAGE.md#transaction-outcome).
- Sibling pages: [repo_sync_indices.md](repo_sync_indices.md),
  [action_pkg_insert.md](action_pkg_insert.md), [action_pkg_remove.md](action_pkg_remove.md),
  [txstore class map](https://github.com/vinklat/txstore/blob/v0.1.5/docs/development/class.md).
