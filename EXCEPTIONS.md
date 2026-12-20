# Exception contract

Owns: domain exception classes, their owning modules, and the CLI exit groups, messages, and
statuses. Routing → [AGENTS.md](AGENTS.md#canonical-sources).

## Rules

- Raise typed domain exceptions, never bare `Exception`.
- Define an exception in the module that owns the failure. A txstore class is imported from its
  façade and grouped by `cli.py` like any domain class; its raising conditions are txstore's.
- Preserve the original cause with `raise ... from exc` when wrapping.
- Catch broad exceptions only at the CLI boundary; only `cli.py` groups exceptions, and it exits →
  [STYLE.md](STYLE.md#layers).
- Contracts write failures as `condition → ExceptionClass (group)` using the groups below.

## Domain exceptions

| Exception | Module | Meaning |
| -- | -- | -- |
| `ActionException` | `action/__init__.py` | Orchestration failure, including "no package matched" and unsupported history operations |
| `RepoReadException` | `repo/__init__.py` | Repository read or update failure |
| `RepoSyncException` | `repo/repo_sync.py` | Sync or mirror failure |
| `ReleaseReadException` | `repo/release.py` | Release parse or verify failure |
| `ReleaseNotFoundException` | `repo/release.py` | Neither a root `Release` nor an `InRelease` exists; subclass of `ReleaseReadException` |
| `ReleaseWriteException` | `repo/release.py` | Release signing failure, including an empty signature from GnuPG, or a root save with GPG verification on and no `GnuPG` |
| `ReleaseFreshnessException` | `repo/release.py` | Source Release expired, older than the target Release, missing its `Date`, or carrying a malformed date |
| `PackagesException` | `repo/packages.py` | Packages or Sources index parse or serialize failure, or a mutation of the read-only Sources index |
| `PackagesNotFoundException` | `repo/packages.py` | No index file the Release lists for an arch is in storage; subclass of `PackagesException` |
| `PackageException` | `repo/package.py` | Single package parse or serialize failure |
| `ComponentException` | `repo/component.py` | Component load failure, or an index slot refused for an invalid architecture |
| `ChangesException` | `repo/changes.py` | `.changes` parse or validation failure |
| `DebFileException` | `repo/debfile.py` | `.deb` inspection failure |
| `RepoParamsException` | `repo/params.py` | Invalid deb source or params |
| `GPGVerifyException` | `repo/gnupg.py` | GPG verification or keyring failure |
| `ChecksumException` | `repo/hashes.py` | Digest mismatch or distrustful object |
| `StorageException` | `txstore` | Backend failure; its remapping at construction → [STORAGE.md](STORAGE.md#construction) |
| `StorageNotFoundException` | `txstore` | Object missing on `get` / `get_stream`; subclass of `StorageException` |
| `StorageNotSupportedException` | `txstore` | Operation a read-only, write-only, or non-transactional backend lacks; subclass of `StorageException` and `NotImplementedError` |
| `StorageLockTimeoutException` | `txstore` | S3 history lock not acquired within txstore's acquire timeout → [txstore STORAGE.md](https://github.com/vinklat/txstore/blob/v0.1.6/STORAGE.md#locking); subclass of `StorageException` |

## CLI exit groups

`cli.py` logs the original exception, prints the group's exit message, logs each note the exception
carries at WARNING, and exits 1. A write's notes state its transaction outcome →
[STORAGE.md](STORAGE.md#transaction-outcome). The caught lists are enumerations and mirror the
`except` tuples in `cli.py` exactly.

| Group | Caught exceptions | Exit message |
| -- | -- | -- |
| Read | `RepoReadException`, `GPGVerifyException`, `ComponentException`, `ChangesException`, `DebFileException`, `PackageException`, `PackagesException`, `ReleaseReadException` | `Can't read repository.` |
| Distrustful | `ChecksumException`, `ReleaseFreshnessException` | `Distrustful object.` |
| Write | `ReleaseWriteException` | `Can't write repository.` |
| Sync | `RepoSyncException` | `Sync failed.` |
| Lock | `StorageLockTimeoutException` | `Another writer holds the history lock. Wait for the other debkit run to finish; a lock left by a crashed run expires on its own or can be deleted.` |
| Generic | `ActionException`, `RepoParamsException`, `StorageException` | original message |

Exits outside the groups:

| Condition | Exit |
| -- | -- |
| Argparse usage error, including `ArgumentTypeError` from a type converter, an invalid `DEBKIT_*` value, a missing required option, or a verification-switch conflict → [CRYPTO.md](CRYPTO.md#verification-switches) | Usage text, status 2 (group Usage) |
| `check` finds an inconsistent repository | `Repository is not consistent.`, status 1 |
| A builtin `ValueError` or other programming error | Uncaught: the exception hooks log it once logging is configured → [STYLE.md](STYLE.md#logging), status 1, never an input-error message |

## Orchestration vs repo semantics

| Condition | Result |
| -- | -- |
| `remove` matches no package | `RepoRW.remove_pkg` returns `False` → `ActionException` (Generic). |
| `insert` target without a root `Release` or `InRelease` | `ReleaseNotFoundException` only: a new repository is set up; any other `ReleaseReadException` (Read) stops the run, so an existing repository is never set up again. |
| `sync` or `check` target without a root `Release` or `InRelease` | `ReleaseNotFoundException` only: `sync` treats the target as empty, `check` reports it inconsistent; any other `ReleaseReadException` (Read) stops the run. |
| Release save that cannot be signed → [CRYPTO.md](CRYPTO.md#gpg) | `ReleaseWriteException` (Write). |
| Release file cannot be put | `StorageException` (Generic). |
| `log` / `revert` / `prune` failures | → [STORAGE.md](STORAGE.md#history-commands) |
| A storage URL txstore refuses | → [VALIDATION.md](VALIDATION.md#storage-urls) |

## Maintenance

Add the class in the owning module and its row here, and adjust the catch tuple in `cli.py` when
exit behavior changes; `tests/test_cli_main.py` asserts every group message →
[TESTING.md](TESTING.md#required-coverage). `scripts/check_docs.py` verifies both tables against the
code; raise and test coverage per class → [TESTING.md](TESTING.md#required-coverage).
