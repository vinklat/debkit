# Structure and dependency contract

Owns: directories, module ownership, internal import directions, and the txstore boundary. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

## Layout

| Path | Owns |
| -- | -- |
| `src/debkit/__init__.py` | `__version__`, read from the installed distribution → [SETUP.md](SETUP.md#release). |
| `src/debkit/__main__.py` | `python -m debkit` entry. |
| `src/debkit/cli.py` | Entry point (`debkit` console script); exit groups → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups); the only `sys.exit` caller → [STYLE.md](STYLE.md#layers). |
| `src/debkit/argparser.py` | `build_parser()`, `parse_cli()`, the global and S3 flags → [CONFIG.md](CONFIG.md). |
| `src/debkit/argtypes.py` | CLI type converters for flags and their variables → [VALIDATION.md](VALIDATION.md#principles). |
| `src/debkit/_options.py` | `EnvArgumentParser`: options that fall back to a `DEBKIT_*` variable, then a default → [CONFIG.md](CONFIG.md#resolution). |
| `src/debkit/_env.py` | Environment access → [CONFIG.md](CONFIG.md#resolution); value rules → [VALIDATION.md](VALIDATION.md#environment-values); the environment of a child process → [CONFIG.md](CONFIG.md#secrets). |
| `src/debkit/_logging.py` | `configure_logging()`: root handler, plain or JSON lines, message cut, and escaping exception hooks → [STYLE.md](STYLE.md#logging). |
| `src/debkit/_escape.py` | `escape_control()`, `escape_traceback()`, `quote_brief()`, `brief_error()`, `cut_text()`: untrusted text escaped, quoted, and cut → [STYLE.md](STYLE.md#logging). |
| `src/debkit/action/__init__.py` | `ActionException`, `open_storage()`, `storage_url()`, `history_retention()`, `verify_policy()`, `redirect_policy()`, the `attach_storage_*` helpers, `open_repo()`, `open_target_repo()`, `Action` base → [STORAGE.md](STORAGE.md#construction). |
| `src/debkit/action/__init__.py` output | `emit()`: the brief or JSON report → [CONFIG.md](CONFIG.md#output-flag). |
| `src/debkit/action/__init__.py` writes | `recorded_write()` and its outcome notes → [STORAGE.md](STORAGE.md#transaction-outcome). |
| `src/debkit/action/action_pkg.py` | `ActionPkgView`: list (`list_packages()`), dump, stats; `ActionInsert`: insert; `ActionRemove`: remove; `ActionPkgWrite`: the write base of both. |
| `src/debkit/action/action_sync.py` | `ActionSync`: sync; `ActionCheck`: check; the selection both read → [CONFIG.md](CONFIG.md#check). |
| `src/debkit/action/action_history.py` | `ActionLog`: log; `ActionRevert`: revert; `ActionPrune`: prune; `ActionHistory`: their storage-root base → [STORAGE.md](STORAGE.md#history-commands). |
| `src/debkit/repo/__init__.py` | `Repo` base: index loading and checksum verification → [CRYPTO.md](CRYPTO.md#verification-order); the mirror index set → [VALIDATION.md](VALIDATION.md#index-selection); logging what a root Release selection drops, once per repository (`Repo._select`) → [STYLE.md](STYLE.md#logging). |
| `src/debkit/repo/params.py` | `RepoParams` value object → [VALIDATION.md](VALIDATION.md#debian-source-strings); index-path layout → [VALIDATION.md](VALIDATION.md#repository-index-paths); pseudo-architectures and `is_valid_arch()` → [VALIDATION.md](VALIDATION.md#architectures). |
| `src/debkit/repo/params.py` file names | Payload file names, `is_package_file()`, and index keys, `RepoParams.is_index_key()` → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `src/debkit/repo/params.py` purge scope | Which unclaimed held paths a check may read as orphans, `RepoParams.in_purge_scope()` → [VALIDATION.md](VALIDATION.md#purge-scope). |
| `src/debkit/repo/repo_rw.py` | `RepoRW`: read/write repository mutations, and `check()` of its own storage against its indices → [CONFIG.md](CONFIG.md#check). |
| `src/debkit/repo/shared_root.py` | What the other dists of a shared root claim (`SharedRoot`, `shared_root_claims()`) → [VALIDATION.md](VALIDATION.md#index-selection). |
| `src/debkit/repo/repo_sync.py` | `RepoSync`: sync planning into a `SyncPlan` and transfer between repositories. |
| `src/debkit/repo/index_selection.py` | `IndexSelection`: which Release-listed indices a mirror carries; `ComponentNames`: the component a key splits at; `parse_listed_index()` → `ListedIndex`, `listed_index_heads()`, `ends_in_index_dir()`, `cut_to_component_depth()`, `MAX_COMPONENT_SEGMENTS`: index-path shape → [VALIDATION.md](VALIDATION.md#index-selection). |
| `src/debkit/repo/repo_diff.py` | Index and file diffing. |
| `src/debkit/repo/log_cap.py` | `CappedLines`, `LINES_MAX`: one walk's per-record lines capped, then counted; `named_first()`: the first `LINES_MAX` names a line or error shows → [STYLE.md](STYLE.md#logging). |
| `src/debkit/repo/probe.py` | `Probe`: the existence checks of a load, which read a refused file as missing → [VALIDATION.md](VALIDATION.md#index-loading), [CRYPTO.md](CRYPTO.md#gpg); `is_refusal()`: the HTTP statuses that count, for a sync transfer too. |
| `src/debkit/repo/release.py` | `Release`: per-component Release file parse and write; `RootRelease`: the root one's load, signature verify and sign, freshness → [CRYPTO.md](CRYPTO.md#gpg). |
| `src/debkit/repo/release.py` selection | The root Release `Components` and `Architectures` token reader, `select_from_release()` → `ReleaseSelection` → [VALIDATION.md](VALIDATION.md#index-selection), [VALIDATION.md](VALIDATION.md#architectures); the `Components` and `Architectures` writers → [VALIDATION.md](VALIDATION.md#repository-index-paths). |
| `src/debkit/repo/packages.py`, `package.py` | Packages index and record. |
| `src/debkit/repo/sources.py` | `Sources` index expanded into one read-only record per payload file. |
| `src/debkit/repo/component.py` | Component (suite/component) helpers. |
| `src/debkit/repo/changes.py` | `.changes` parsing. |
| `src/debkit/repo/stanza.py` | `parse_stanza()`: a single-paragraph control file read through the email parser → [VALIDATION.md](VALIDATION.md#blank-lines); `FieldMap`, `fold_name()`, `repeated_names()`: field-name folding → [VALIDATION.md](VALIDATION.md#field-names). |
| `src/debkit/repo/debfile.py` | `.deb` introspection. |
| `src/debkit/repo/compress.py` | Index codecs that stop at a size limit → [VALIDATION.md](VALIDATION.md#index-decoding); `codec_for()` picks one by suffix → [VALIDATION.md](VALIDATION.md#repository-index-paths); `read_capped()` and `zstd_decompress()` cap a read or decode → [VALIDATION.md](VALIDATION.md#object-sizes). |
| `src/debkit/repo/gnupg.py` | `GnuPG`: GPG sign and verify; `cleartext_body()`, `canonical_text()`: the signed body of a cleartext message and its line canonicalization → [CRYPTO.md](CRYPTO.md#gpg). |
| `src/debkit/repo/hashes.py` | Debian hash blocks: `parse_hash_block()`, `parse_size()`, `largest_recorded_size()`, `contradicts_size()`, `has_sha()`, `HexDigests`, `ChecksumException`, `refuse_past_recorded_size()`; the algorithm-name lists are imported from txstore directly → [CRYPTO.md](CRYPTO.md#checksums). |
| `tests/` | Test suite → [TESTING.md](TESTING.md#file-layout). |
| `scripts/check_docs.py` | Contract-doc gate → [SETUP.md](SETUP.md#quality-gates). |
| `scripts/render_diagrams.py` | PlantUML renderer and freshness checker → [SETUP.md](SETUP.md#diagrams). |
| `docs/guides/` | Non-canonical user how-tos. |
| `docs/development/` | Non-canonical contributor explanations and diagrams. |
| `docs/development/diagrams/` | PlantUML sources (`*.puml`) and their committed SVG renders → [SETUP.md](SETUP.md#diagrams). |
| `Makefile` | Developer commands and quality gates → [SETUP.md](SETUP.md#quality-gates). |
| `.mdformat.toml` | Markdown formatter options → [SETUP.md](SETUP.md#quality-gates). |
| `.github/` | `workflows/ci.yml` → [SETUP.md](SETUP.md#quality-gates); `debian-test.sh` → [SETUP.md](SETUP.md#dependency-policy); `workflows/release.yml` and `build-constraints.txt` → [SETUP.md](SETUP.md#release). |
| `pyproject.toml`, `uv.lock` | Package metadata, dependencies, tool configuration, version → [SETUP.md](SETUP.md#release). |
| `*.md` at the root | Canonical contracts → [AGENTS.md](AGENTS.md#canonical-sources). |

## Dependencies

```
cli → argparser → action → repo → txstore
```

`tests/test_package.py` asserts each row with `ast` → [TESTING.md](TESTING.md#package-contracts).

| Boundary | Direction |
| -- | -- |
| `cli` | May import any layer for dispatch and exception grouping. |
| Leaves | `_env` and `_escape` import no `debkit` module; `_logging` imports only `_escape`; `_options` imports only `_env`; `argtypes` imports only the standard library and txstore. |
| `action` | Uses `repo`, `_options` for flag registration types, `argtypes` for flag converters, `_escape` for brief output and quoted tokens, and txstore; never imports `cli`, `argparser`, or `_logging`. |
| `repo` | Uses txstore, `debian`, `gnupg`, `_env` for the child-process environment (`child_env`), and `_escape` for quoted tokens and cut error messages (`quote_brief`, `brief_error`); never imports `action`, `cli`, `argparser`, `argtypes`, `_options`, or `_logging`. |
| `repo` internals | `repo/__init__.py` (`Repo`) never imports `shared_root`, `repo_rw`, or `repo_sync`; `shared_root` builds the other dists' `Repo`, and `RepoRW` and `RepoSync` use `shared_root`. |
| Target storage | `RepoSync` reaches its target's storage only through `RepoRW` methods, never its `storage` attribute. |
| `debkit` → `txstore` | Every import is `from txstore import ...` of a name in its `__all__`; a `txstore.<module>` import is a boundary violation. |
| Load-time cycles | None: no import is deferred. |
| Runtime dependencies | Standard library, plus `txstore`, `debian` (`python-debian`), `gnupg` (`python-gnupg`), `humanize`, and `urllib3` → [SETUP.md](SETUP.md#dependency-policy). |

## Naming

| Item | Convention |
| -- | -- |
| Modules | → [STYLE.md](STYLE.md#python-baseline). |
| Layer entry classes | `Action*` and `Repo*` prefixes. |
| Exceptions | `<Owner>Exception`, defined in the module that owns the failure → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| Tests | `test_<module>.py` → [TESTING.md](TESTING.md#file-layout). |

## Maintenance

Adding, renaming, or moving a module updates its row here in the same change. An import in a new
direction is a contract change to the dependencies table first, with the matching assertion in
`tests/test_package.py`. A new runtime dependency updates the Runtime dependencies row, the
dependency list in `tests/test_package.py`, and `.github/debian-test.sh` together →
[SETUP.md](SETUP.md#dependency-policy).
