# Storage integration contract

Owns: how debkit constructs storage, records its writes as transactions, and serves the history
commands. Routing → [AGENTS.md](AGENTS.md#canonical-sources).

Storage is the [txstore](https://github.com/vinklat/txstore) package; its contracts own the
`Storage` interface, backends, transactions, footmarks, history files, retention rules, locking, S3
ACL handling, and digests →
[txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md). This file states
only what debkit chooses.

## Construction

`open_storage()` in `action/__init__.py` is debkit's only `make_storage` call; how actions reach
storage → [STYLE.md](STYLE.md#layers).

| Input | Rule |
| -- | -- |
| URL | `open_storage()` passes `storage_url()` of the value to `make_storage` → [VALIDATION.md](VALIDATION.md#storage-urls). |
| `create_path` | Set only on the write target of `insert` and `sync`: creates the S3 bucket or FS directory when missing. |
| `remove` target | Opened without `create_path`: a removal cannot set up a repository; a missing FS directory or S3 bucket fails at txstore's history lock → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#locking), → `StorageException` (Generic). |
| `--incoming-url` | Opened without `create_path`; a missing upload → `DebFileException` or `ChangesException` (Read). |
| `verify_ssl` | `not (skip_verify or skip_verify_ssl)` → [CRYPTO.md](CRYPTO.md#verification-switches). |
| `s3_access`, `s3_secret` | The resolved `--s3-access` and `DEBKIT_S3_SECRET` values, unset ones left to txstore → [CONFIG.md](CONFIG.md#resolution); an `s3://` URL missing either key is a construction failure below. |
| `s3_default_acl` | `--s3-default-acl` → [CONFIG.md](CONFIG.md#storage-flags); its default is public because an apt repository serves its objects anonymously. |
| `s3_bucket_acl` | `--s3-bucket-acl`, else none; never derived from the object ACL, since a public bucket ACL lists every key. |
| `http_redirects` | `redirect_policy()`: none unless the repository is in the Redirect scope, `--allow-redirects` is set, and every verification is on → [CRYPTO.md](CRYPTO.md#verification-switches); then `--redirect-targets`, else an empty policy → [CONFIG.md](CONFIG.md#global-flags). |
| Redirect scope | Passed only for a repository opened with a `GnuPG`: `--source-url`, and the `--target-url` of `check`, `dump`, `list`, `stats`, `insert`, and `remove`. |
| Redirect scope, excluded | A `sync` target, `--incoming-url`, and a `log`, `revert`, or `prune` target follow none. |
| Redirect scope reads | Every body a decision rests on is checked by GPG or a digest before use → [CRYPTO.md](CRYPTO.md#verification-order). |
| Redirect scope, other dists | A root's other dists load unverified only from a storage that lists → [VALIDATION.md](VALIDATION.md#index-selection); `http(s)` cannot → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#storage-abi). |
| Redirect rules | Which redirects a policy follows → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#http-redirects). |
| Redirect risks | What the rules leave open → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#redirect-residual-risks). |
| Rejected URL | → [VALIDATION.md](VALIDATION.md#storage-urls) |
| Construction failure | `make_storage` raising `StorageException` (empty URL, no host, unresolved S3 key, uncreatable path, refused AWS environment, an empty S3 CA bundle with TLS verification on, an unresolvable S3 CA bundle path on a created target): `--target-url` or `--source-url` → `RepoReadException` (Read). |
| Construction refusals | Which AWS settings txstore or botocore refuse → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#construction). |
| Construction failure, plain URL | The same on `--incoming-url` or a `log`, `revert`, or `prune` target → `StorageException` (Generic). |

## Storage errors

| Condition | Result |
| -- | -- |
| History lock timeout on a write, `revert` without `--dry-run`, or `prune`; S3 only | → `StorageLockTimeoutException` (Lock) |
| Backend failure | Any other → `StorageException` (Generic) |
| Redirect refused, `--incoming-url` `.changes` read or `.deb` control read | → `ChangesException` or `DebFileException` (Read) |
| Redirect refused, any other read | → `StorageException` (Generic) |
| Redirect refused, root `Release` | → `RepoReadException` (Read) |
| Redirect refused, unskippable per-arch `Release` | → `ComponentException` (Read); which loads cannot skip → [VALIDATION.md](VALIDATION.md#index-loading) |
| Redirect refused, `sync` transfer | Logged and retried, then → `RepoSyncException` (Sync) |
| Redirect refused, `check` payload | Logged and counted as failed; `check` then reports the repository inconsistent → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups) |
| Redirect refused, logging | A skipped architecture logs it as its cause → [VALIDATION.md](VALIDATION.md#index-loading); txstore's message, warning, and remedy → [txstore VALIDATION.md](https://github.com/vinklat/txstore/blob/v0.1.9/VALIDATION.md#http-redirects) |
| Object missing on `get` or `get_stream` | → `StorageNotFoundException` (Generic), unless debkit re-raises it; a construction failure on `--target-url` or `--source-url` is re-raised → [Construction](#construction) |

## Transactions

| Rule | Behavior |
| -- | -- |
| Scope | `insert`, `remove`, `sync`, and `check --fix` run their writes inside one `recorded_write()`, which wraps `maybe_transaction`; `sync --verify-existing` deletes inside the sync's transaction → [CRYPTO.md](CRYPTO.md#verification-failures). The read-only commands record nothing. |
| Load | Every write command reads its target inside the transaction, after `history_lock` is granted, so a peer's commit is never saved over from a stale read. |
| Retention | `Action.__init__` builds `HistoryRetention.from_env(keep=..., max_age_days=...)` from `--history-keep` and `--history-max-age` and passes it through `recorded_write()` to `maybe_transaction`, so a recorded write prunes expired history → [CONFIG.md](CONFIG.md#global-flags). |
| Non-transactional target | An HTTP target runs the body without a transaction or history. |
| Digest metadata | `RepoRW.record_digests` stores a payload's digests as its object metadata on every sync transfer, for a held payload read back as the source's bytes, and for each valid payload under `check --fix` and under `sync --verify-existing` without `--indices-only`. |
| Digest metadata, use | A later sync skips a held payload whose recorded digest metadata matches; when the recorded `Size` counts too → [VALIDATION.md](VALIDATION.md#index-selection). |
| Failure | The body's exception propagates after txstore discards the staged footmarks; a partial commit on an unreachable backend is repaired by re-running `sync --verify-existing`. What the CLI reports → [Transaction outcome](#transaction-outcome). |

## Transaction outcome

When a write fails, `recorded_write()` adds a note (`add_note`) to the propagating exception saying
what the write left on the target; the CLI reports it →
[EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). The outcome follows where the write ended, never the
exit group.

| Where the write ended | Note |
| -- | -- |
| Before the body: lock, history load, or begin | none; nothing was staged |
| Body, transactional target | `The transaction was rolled back; the target is unchanged.` Also when the discard fails → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.9/STORAGE.md#failure-semantics); footmarks left → [History commands](#history-commands) `prune --orphans`. |
| Commit or history record | `` The commit or its history record failed; the target may be partially updated, and `revert` may not undo it. `` Repair → [Transactions](#transactions) `Failure`. |
| Body, non-transactional target | none |
| Write committed, command still fails | `check --fix` that still finds the repository inconsistent: `Transaction closed.` at INFO, then its exit → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups); no note. |
| No failure, transactional target | `Transaction closed.` at INFO, also for a body that staged nothing and so recorded no history; the stdout report is unchanged. |

## History commands

| Command | Rule |
| -- | -- |
| Scope | `log`, `revert`, and `prune` address the storage root: the `--target-url` dist and component fields are optional and select nothing; what they may hold → [VALIDATION.md](VALIDATION.md#debian-source-strings). |
| Guard | A non-transactional backend → `ActionException` (Generic). |
| `log` | Lists `{id, timestamp}` records in file order; `-o json` prints the array as the history file stores it. |
| `revert` | Reverts the latest recorded transaction; empty history → `ActionException` (Generic). `--dry-run` names it without reverting. |
| `prune` | Applies the retention policy above; `--orphans` also reclaims footmarks of no recorded transaction; `--dry-run` reports the same paths without deleting. |
| Lock timeout | Not wrapped into `ActionException` → [Storage errors](#storage-errors). |
| Storage failure | Any other `StorageException`, including a malformed history file → `ActionException` (Generic). |

## Maintenance

Change how debkit calls txstore here and in `action/__init__.py` or `action/action_history.py`
together. A behavior txstore owns is changed in txstore; debkit raises its `txstore` floor in
`pyproject.toml` when it needs the change → [SETUP.md](SETUP.md#dependency-policy).
