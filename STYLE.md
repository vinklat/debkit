# Coding contract

Owns: coding conventions, logging rules, layer responsibilities, and performance rules; prevails on
style conflicts. Routing → [AGENTS.md](AGENTS.md#canonical-sources).

## Python baseline

- Use the [SETUP.md prerequisites](SETUP.md#prerequisites-and-install) Python floor. Apply PEP 8
  where Ruff is silent, strict type hints, and Google-style docstrings for public symbols. Docstring
  `Args:`, `Attributes:`, `Returns:`, and `Yields:` entries do not repeat the annotated types.
- Ruff owns formatting, lint, and import order at line length 100: standard library, third-party
  (`txstore` among them), then `debkit`. Gates → [SETUP.md](SETUP.md#quality-gates).
- Every module starts with `from __future__ import annotations` (Ruff `I002`); annotations use the
  PEP 604 and PEP 585 forms, e.g. `str | None` and `list[str]` (Ruff `UP`).
- mypy runs in strict mode with `warn_unreachable` over `src/debkit`, `tests`, and `scripts`;
  `# type: ignore` names its error code.
- No commented-out code (Ruff `ERA`) and no `TODO`-style markers in code (Ruff `FIX`); record
  planned work and deviations in [ROADMAP.md](ROADMAP.md#known-deviations).
- A `# noqa` names an enabled Ruff rule the line breaks (`RUF100` flags any other); no pragmas for
  tools outside the gates.
- In `src/debkit`, import at module top; no import is deferred →
  [STRUCTURE.md](STRUCTURE.md#dependencies). Tests and scripts are exempt.
- Use snake-case modules; a leading underscore marks a module that only debkit imports.
- No side effects at import time: no argv parsing, environment reads, network, or filesystem writes.
  Expose such logic through functions callers and tests invoke, e.g. `argparser.parse_cli`.
- Prefer immutable inputs and results; do not mutate a caller's namespace or dict.

## Layers

| Layer | Contract |
| -- | -- |
| `cli.py` | Parses args, configures logging, dispatches actions, maps exceptions to exit groups → [EXCEPTIONS.md](EXCEPTIONS.md#cli-exit-groups). The only `sys.exit` caller. |
| `argparser.py` | Builds the parser through `_options.EnvArgumentParser`; its type converters live in `argtypes.py`, and a bad value → `ArgumentTypeError` (Usage) → [VALIDATION.md](VALIDATION.md#principles). |
| `Action*` | Orchestrates `Repo*` objects and output. Reaches storage only through the helpers below; never instantiates a backend or implements repo logic. Wraps writes in `recorded_write()` → [STORAGE.md](STORAGE.md#transactions). |
| `Action*` storage | A repository through `open_repo()` or `open_target_repo()`, which tie its redirect policy to its `GnuPG` → [STORAGE.md](STORAGE.md#construction); other storage through `open_storage()` or `attach_storage_root()`. |
| `Repo*` | Operates on a txstore `Storage` plus `RepoParams`, never on raw URLs or backend SDKs. |

Import directions → [STRUCTURE.md](STRUCTURE.md#dependencies).

## Logging

- A module that logs does so through `logger = logging.getLogger(__name__)`, never the root logger
  (Ruff `LOG`), and installs `logging.NullHandler()` on it.
- Use `%` formatting in logger calls, never f-strings or `str.format` (Ruff `G`).
- Only `cli.main` configures handlers, through `_logging.configure_logging`; format values →
  [CONFIG.md](CONFIG.md#global-flags).
- Keep messages factual and low-noise; secrets never appear → [CONFIG.md](CONFIG.md#secrets).
- Quote a token read from a Release or another stored file through `_escape.quote_brief`, which cuts
  it at `BRIEF_MAX` (80) characters, in a log line or exception message. The quote delimits and
  bounds the token; a value built from one (a path naming a Release component or architecture, a key
  a Release lists) is quoted as a token too. An operator's value (a flag, a variable, a deb source
  string) needs no quote: the handler escapes it.
- A per-item log line shows a caught error through `_escape.brief_error`, which cuts its message at
  `ERROR_MAX` (256) characters: a storage error names its whole key →
  [txstore CONFIG.md](https://github.com/vinklat/txstore/blob/v0.1.5/CONFIG.md#secrets).
- A cut in a message is counted after the kept text as `...(+N chars)`.
- The CLI handler (`_logging.configure_logging`) cuts each message at `_logging.MESSAGE_MAX` (4096)
  characters, then escapes it (`_escape.escape_control`), in `plain` and `json` alike, bounding text
  a call site cannot quote; it is the one terminal-safety layer, so a call site never quotes or cuts
  for that reason. It counts characters before escaping, so a shown line can reach ten times that
  (`\UNNNNNNNN`).
- Escaping turns control characters except tab into `\xNN`, and Unicode format characters (bidi,
  zero-width, tag), U+2028/U+2029, and lone surrogates (U+D800–DFFF) into `\uNNNN` (`\UNNNNNNNN`
  above U+FFFF).
- A record's traceback or stack is escaped with its newlines kept, each line cut at `MESSAGE_MAX`
  first and, in `plain`, indented so only a record's first line starts at column 0. Past
  `_logging.TRACEBACK_HEAD` (200) + `TRACEBACK_TAIL` (20) lines, the middle is counted as
  `...(+N lines)`.
- `configure_logging` sets `sys.excepthook` and `threading.excepthook`: an uncaught exception logs
  at CRITICAL through the handler.
- A KeyboardInterrupt logs `Interrupted.` at WARNING, with its traceback only at DEBUG; a thread
  ending through `SystemExit` logs nothing.
- `configure_logging` sets `sys.unraisablehook`: an exception Python ignores, as one raised in a
  finalizer, logs at ERROR through the handler.
- A record that fails to format, a debkit bug, logs one escaped `--- Logging error:` line naming the
  failure and where it was logged.
- Drop a write to stderr that fails (a closed pipe, a stream that cannot encode the line), as
  `logging.Handler.handleError` does, so a log call never raises into its caller or an excepthook's
  unescaped fallback.
- Make each of the three hooks, when it fails itself (as on a second interrupt), write one fixed
  `--- Logging error:` line instead of raising into Python's unescaped fallback.
- Log a walk over untrusted records that warns per record before any work (root Release tokens and
  listed index paths, index stanzas, Release-owned paths in indices, source digests, shared-root
  dists) through `log_cap.CappedLines`: at most `LINES_MAX` (10) lines, then one counting the rest.
- Name the first `LINES_MAX` records in an error or summary naming such records (held payloads a
  sync would overwrite, the shared-root dists kept, the payloads a sync still failed after its
  retries, the refused stanzas a rewrite leaves out, the source indices no payload of which can be
  mirrored, the deleted and refused keys of a sync's JSON report) and count the rest.
- Never cap a per-item line of the work itself (a verify, copy, or check failure, a held payload a
  sync copies again, a `check` listing) or the `using its indices` line naming the architectures a
  load selects: each is the only record of which item failed or was selected.
- End a shared-root walk that leaves the root incomplete with one uncapped line counting its unsafe
  dist names, the dists failing to load, and the `dists/` paths under no dist's Release, since a
  failure past the cap is only counted.
- Log the root Release token walks of every `Repo` selection (`load`, `get_archs`, the mirror index
  set) through `Repo._select`, each line once per repository; the selection query
  (`release.select_from_release`) logs nothing. Log an unsafe index path the root Release lists once
  per repository too, and the count of own-tree binary packages it lists in one line.
- A Release token reader returns why it dropped a token as a `DropReason`, whose value is the
  wording `Repo` logs, so the reader's tests compare reasons and the wording lives in one place.
- Log only a Release's identifying, date, and selection fields on load (`release.py`
  `_LOGGED_FIELDS`), never every field.
- Exception raising and chaining rules → [EXCEPTIONS.md](EXCEPTIONS.md#rules).

## Performance

| Concern | Rule |
| -- | -- |
| Large objects | Stream with `get_stream`, `put_stream`, and `transfer`, and digest with `get_digests`; never load a package just to digest it. |
| Digests | Reuse txstore's `ChecksumOpen` for in-flight calculation → [CRYPTO.md](CRYPTO.md#checksums). |
| Lookups | Avoid repeated full scans when a stable key lookup is available. |
| Remote-sized input | A lookup over remote Release fields or keys stays linear in their total length: walk a key by `/` segment; never slice a key at every `/` or try each name in turn. |

## Maintenance

Style rules change here and in `pyproject.toml` together. A change to what a layer may do also
updates the corresponding row in [STRUCTURE.md](STRUCTURE.md#dependencies).
