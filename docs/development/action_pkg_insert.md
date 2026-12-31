# ActionInsert.insert behavior

Explains how [`ActionInsert.insert`](../../src/debkit/action/action_pkg.py) copies one or more
`.deb` packages from the incoming storage into the target repository: either a `.changes` upload or
a single `.deb`, never both, inside one transaction so pool objects and rewritten indices commit
together. Rules are owned by [STYLE.md](../../STYLE.md#layers) (action layer),
[CONFIG.md](../../CONFIG.md#insert) (flags),
[VALIDATION.md](../../VALIDATION.md#debian-source-strings) (deb source and file rules),
[VALIDATION.md](../../VALIDATION.md#filename-safety) (upload names),
[VALIDATION.md](../../VALIDATION.md#field-names) (control and `.changes` field names),
[VALIDATION.md](../../VALIDATION.md#index-loading) (which index files load),
[VALIDATION.md](../../VALIDATION.md#architectures) (which architectures a package goes to),
[VALIDATION.md](../../VALIDATION.md#repository-index-paths) (index forms a save writes),
[CRYPTO.md](../../CRYPTO.md#verification-failures) (`.changes` and payload digests),
[VALIDATION.md](../../VALIDATION.md#object-sizes) (payload size caps),
[EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups) (exit groups),
[STORAGE.md](../../STORAGE.md#construction) (redirect scope),
[STORAGE.md](../../STORAGE.md#transactions) (transaction behavior), and
[STORAGE.md](../../STORAGE.md#transaction-outcome) (failed-write notes). The user-facing walkthrough
is in [examples.md](../guides/examples.md#add-packages-from-a-changes-upload).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| Orchestration | `action/action_pkg.py` | `ActionInsert.insert` takes each `.deb`'s `max_size` from the pinned `.changes` (`recorded_size()`) and checks the transferred digests |
| Payload cap | `repo/hashes.py` | `refuse_past_recorded_size()` names a capped read or transfer as `ChecksumException` → [VALIDATION.md](../../VALIDATION.md#object-sizes) |
| Control read | `repo/debfile.py` | `DebFile._read_control()` reads a backend that cannot seek whole, capped at `max_size` |
| Unloaded index | `repo/repo_rw.py` | `RepoRW.load_unloaded()` loads the listed indices the target's load left out and returns their snapshot |
| Pool transfer | `repo/repo_rw.py` | `RepoRW.held_digests()` checks the pool key; `RepoRW.transfer_from()` passes `max_size` to the copy |

## Activity diagram

![Activity diagram](diagrams/action-pkg-insert-activity.svg)

## Sequence diagram

![Sequence diagram](diagrams/action-pkg-insert-sequence.svg)

## Details that matter

- Only a target with neither `Release` nor `InRelease` is set up as a new repository; any other read
  failure stops the run, so an existing repository is never set up again →
  [EXCEPTIONS.md](../../EXCEPTIONS.md#orchestration-vs-repo-semantics).
- `maybe_transaction` holds `history_lock` for the whole body, bulk transfers included, so a
  concurrent writer on the same root waits and — on S3 — fails after txstore's lock acquire timeout
  → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#locking), exiting
  through the Lock group → [STORAGE.md](../../STORAGE.md#storage-errors). A malformed
  `.transactions.json` aborts the run before `transaction_begin` →
  [STORAGE.md](../../STORAGE.md#transactions).
- The target is loaded and copied for the diff only after `history_lock` is granted, so a peer that
  commits while this run waits is read, not saved over →
  [STORAGE.md](../../STORAGE.md#transactions).
- An unsafe `.changes` entry, `Package` or `Source` name, `Version`, or pool path is refused before
  any transfer → [VALIDATION.md](../../VALIDATION.md#filename-safety). A `.deb` whose transferred
  digests differ from its `.changes` entry is refused after it →
  [CRYPTO.md](../../CRYPTO.md#verification-failures); with digests checked, one longer than the
  `Size` that entry lists is refused during it, or during the whole-file read of a backend that
  cannot seek; when a cap applies → [VALIDATION.md](../../VALIDATION.md#object-sizes).
- The pool key holds no dist and no arch beyond the upload file name, so other dists and arch
  indices may list it; a pool key already holding different bytes is refused after the transfer and
  the `.changes` digest check, read through once before it, and an identical upload passes →
  [VALIDATION.md](../../VALIDATION.md#filename-safety).
- A flat root `Release` can still list the pool key of a file that `check --fix`, or a `remove` by
  an older debkit, deleted; `RepoRW.insert_pkg()` drops one that records other bytes, or `check`
  would refuse the new bytes → [VALIDATION.md](../../VALIDATION.md#filename-safety).
- `transfer_from` is the only path that writes package content; index files (`Packages`, `Release`,
  and its signatures) are emitted by `target.save()` only when the diff is non-empty or a flat
  `Release` entry was dropped → [CRYPTO.md](../../CRYPTO.md#gpg).
- `target.save()` leaves no root Release entry describing the old content of an index it changed: it
  may refresh or unlist the entry of a form it does not write, and an unlisted file stays in storage
  → [VALIDATION.md](../../VALIDATION.md#repository-index-paths).
- `target.save()` adds an architecture the package brought to the ones the root Release declares, so
  the commands that take theirs from it, as `list` and `remove`, read its index; a Release that
  declares none is left so → [VALIDATION.md](../../VALIDATION.md#repository-index-paths).
- An index the package goes to that the root Release lists and the target's load left out is loaded
  before the transfer, and joins the diff's snapshot, so the packages it already lists are kept and
  not reported as inserted; a held one that does not load discards the transaction. One that is
  unlisted, or not held in any form, is started anew →
  [VALIDATION.md](../../VALIDATION.md#index-loading).
- An unlisted per-arch `Release` is never read, so it cannot stop a verified insert →
  [VALIDATION.md](../../VALIDATION.md#index-loading).
- Any in-loop failure (corrupt `.deb`, transport error, digest mismatch) discards every staged
  footmark and leaves the live repository untouched → [STORAGE.md](../../STORAGE.md#transactions).
- A write that fails inside its transaction ends with a note on what it left on the target, and a
  closed one logs `Transaction closed.` → [STORAGE.md](../../STORAGE.md#transaction-outcome).
- A non-transactional target skips begin, commit, and discard entirely →
  [STORAGE.md](../../STORAGE.md#transactions).
- Which of its storages follow redirects → [STORAGE.md](../../STORAGE.md#construction) (Redirect
  scope).
- A refused `.deb` or `.changes`, a digest mismatch, and an orchestration failure each exit through
  their group; a builtin `ValueError` exits outside the groups →
  [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); a refused redirect on `--incoming-url` →
  [STORAGE.md](../../STORAGE.md#storage-errors).

## Testing notes

`tests/test_action_pkg.py` covers argument combinations, error propagation, and the transaction
wiring (begin/commit on success, discard on failure, no-op on a non-transactional storage);
`tests/test_repo_rw.py` covers the index mutations and a new flat repo dropping `Components` named
in any case; `tests/test_debfile.py` and `tests/test_changes.py` cover the upload-name refusals;
`tests/test_debfile.py` drops a control file's `Filename`, `Size`, and digests in any case;
`tests/test_repo_package.py` reads a stanza's fields in any case and writes one field per name;
`tests/test_changes.py` reads `Architecture` and `Checksums-Sha256` named in any case;
`tests/test_action_pkg.py` targets the arch a control file's `architecture:` names in any case and
refuses a lowercase `architecture: source`; `tests/test_debfile.py` files the pool path under a
lowercase `source:`; `tests/test_stanza.py` covers `FieldMap`; `tests/test_action_pkg.py` refuses
other bytes under a held pool key on a real `StorageFS`, drops a flat `Release` entry of the pool
key, and keeps a peer's insert committed while the run waited for the lock;
`tests/test_action_pkg.py` also refuses a `.deb` past the `Size` its checked `.changes` lists, takes
one at that size, and leaves an unchecked `.changes` or a bare `.deb` uncapped;
`tests/test_action_pkg.py` leaves an unlisted per-arch `Release` untouched and replaces one when the
insert starts the arch's index, and leaves no Release entry of the old index;
`tests/test_action_pkg.py` keeps the packages of an index the load left out, componented and flat,
starts a missing one, and stops on one that does not load; `tests/test_action_pkg.py` also declares
a new architecture, leaves an empty `Architectures` alone, and leaves `binary-all` unchanged, and
`tests/test_release.py` covers which field takes the architecture; `tests/test_repo_rw.py` covers
`load_unloaded` alone, its refusals and a new repository included; `tests/test_debfile.py` covers
the capped whole-file read of a backend that cannot seek; `tests/test_repo_rw.py` covers
`transfer_from` forwarding the cap; `tests/test_action_pkg.py` covers that the target follows
redirects and the incoming upload never does; `tests/test_action.py` covers the note
`recorded_write` leaves for each transaction outcome and the `Transaction closed.` log;
`tests/test_cli_main.py` covers how the CLI reports the notes and the Lock group a lock timeout
exits through → [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups); required coverage →
[TESTING.md](../../TESTING.md#required-coverage).

## Related contracts

- [STYLE.md](../../STYLE.md#layers), [CONFIG.md](../../CONFIG.md#insert),
  [VALIDATION.md](../../VALIDATION.md#debian-source-strings),
  [VALIDATION.md](../../VALIDATION.md#filename-safety),
  [VALIDATION.md](../../VALIDATION.md#field-names),
  [VALIDATION.md](../../VALIDATION.md#index-loading),
  [VALIDATION.md](../../VALIDATION.md#architectures),
  [VALIDATION.md](../../VALIDATION.md#repository-index-paths),
  [CRYPTO.md](../../CRYPTO.md#verification-failures),
  [VALIDATION.md](../../VALIDATION.md#object-sizes),
  [EXCEPTIONS.md](../../EXCEPTIONS.md#cli-exit-groups), [STORAGE.md](../../STORAGE.md#construction),
  [STORAGE.md](../../STORAGE.md#transactions), [STORAGE.md](../../STORAGE.md#transaction-outcome),
  [STORAGE.md](../../STORAGE.md#storage-errors).
- Sibling pages: [action_pkg_remove.md](action_pkg_remove.md), [action_sync.md](action_sync.md),
  [repo_sync_indices.md](repo_sync_indices.md),
  [txstore class map](https://github.com/vinklat/txstore/blob/v0.1.9/docs/development/class.md).
