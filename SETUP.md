# Setup and release contract

Owns: install, run, test, quality gates, diagrams, dependency policy, and release. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

## Prerequisites and install

- Python 3.13 or newer, and GnuPG 2.2.20 or newer on `PATH` for `python-gnupg` →
  [CRYPTO.md](CRYPTO.md#gpg). `fs://` metadata needs a filesystem with extended attributes.
- A `zstd` binary on `PATH` to insert a `.deb` whose `control.tar` is zstd-compressed →
  [VALIDATION.md](VALIDATION.md#object-sizes).
- Users: `pip install debkit` (or `pipx install debkit`).
- Contributors: [uv](https://docs.astral.sh/uv/) and GNU make; dependencies resolve from public PyPI
  only. Every command runs from the repository root.

```bash
make install
```

## Run

Flags and `DEBKIT_*` variables → [CONFIG.md](CONFIG.md); worked examples →
[docs/guides/examples.md](docs/guides/examples.md).

```bash
uv run --locked debkit --target-url "https://deb.debian.org/debian bookworm main" list
uv run --locked python -m debkit --help
```

## Test

Harness rules → [TESTING.md](TESTING.md#harness-and-gates); required coverage →
[TESTING.md](TESTING.md#required-coverage).

| Command | Effect |
| -- | -- |
| `make test` | Every test with the coverage gate |
| `uv run --locked pytest tests/test_x.py -k name` | One file or test |

Real-gpg tests need the `gpg` binary on `PATH`; skip and CI behavior →
[TESTING.md](TESTING.md#harness-and-gates).

## Quality gates

Run `make check` before submitting.

| Item | Rule |
| -- | -- |
| Commands | The `Makefile` holds each gate's command line; `make help` lists the targets. |
| Outside make | The release build → [release](#release) and the `debian-testing` job → [dependency policy](#dependency-policy) run outside the `Makefile`. |
| Lock | Targets run tools through `uv run --locked`, which fails on a stale `uv.lock`; after editing `pyproject.toml`, run `uv lock`. |
| Markdown format | `.mdformat.toml` holds the mdformat options, so a direct or editor run formats as `make fmt` does. |
| Formatting | `make fmt` formats Python and Markdown and applies lint fixes; it is not a gate. |
| Markdown scope | The `Makefile` `MD_PATHS` names the Markdown that `make fmt` and `make lint` format: the root `*.md` and `docs/`. |
| CI jobs | `.github/workflows/ci.yml` runs `make install`, then each job runs the target it is named after: `make static` or `make test`; its `debian-testing` job → [dependency policy](#dependency-policy). |
| CI triggers | Pushes to `main`, pull requests, and weekly; release → [release](#release). |

| Gate | Checks |
| -- | -- |
| `make lint` | Python and Markdown are formatted; lint and the strict type check pass → [STYLE.md](STYLE.md#python-baseline) |
| `make docs-check` | `scripts/check_docs.py` passes; its checks are in the next table |
| `make diagrams-check` | → [diagrams](#diagrams) |
| `make build` | The sdist and wheel build |
| `make static` | The gates its `Makefile` prerequisites name: every gate but the tests |
| `make check` | `make static`, then `make test` → [test](#test) |

| `check_docs.py` check | Verifies |
| -- | -- |
| Fences | Every code fence in root contracts and `docs/` closes. |
| Links | Links and anchors in root contracts and `docs/` resolve. |
| Code anchors | Contract anchors cited in code resolve. |
| Config | `CONFIG.md` flags and variables equal the option registrations. |
| Exceptions | `EXCEPTIONS.md` equals the exception classes and the `cli.py` exit groups. |
| Exception coverage | Every exception class has an exit group, a raise, and a test. |
| Group notation | Every `Exception (group)` notation names the group `cli.py` exits through. |
| Line length | Prose stays within 100 columns. |
| Table cells | Every table row has as many cells as its header. |
| Work markers | Contracts carry no `TODO` markers. |
| Docs indexes | Each `docs/*/README.md` links every page beside it. |
| Version | The README version equals the `pyproject.toml` version. |
| Changelog | `CHANGELOG.md` has a dated section for the `pyproject.toml` version. |
| Package sources | Packages resolve from public PyPI only. |
| txstore links | txstore links name the tag of the txstore version `uv.lock` resolves. |
| Diagrams | The fence and embed rules → [diagrams](#diagrams). |
| Make citation form | An inline code span that starts with `make` and a space holds one target name and nothing else. |
| Make citation target | A cited target has `## ` help in the `Makefile`. |
| Make target coverage | This file cites every `Makefile` target with `## ` help. |
| Make phony | `.PHONY` names exactly the `Makefile` targets with `## ` help. |

## Diagrams

GitHub does not render PlantUML, so diagrams are committed as SVG next to their source.

| Rule | Detail |
| -- | -- |
| Source | One diagram per `docs/<dir>/diagrams/*.puml`, wrapped in a bare `@startuml`/`@enduml`. |
| No URL | A source contains no URL: renders run offline. |
| Embed | A document embeds each rendered `.svg` as an inline Markdown image with a bare relative path and an optional title; reference-style images and `<path>` destinations do not count. `check_docs.py` reports an SVG that no document displays that way. |
| Fences | No document opens a `plantuml` or `puml` fence; `check_docs.py` reports one outside another fenced block. |
| Render | `make diagrams` renders each stale source through the pinned `plantuml/plantuml` Docker image with no network. |
| Force | `render_diagrams.py --force` renders every source, stale or not. |
| Docker | Rendering needs Docker; `--check` does not. |
| Stamp | Line 1 of each SVG carries the PlantUML version and a SHA-256 of the image, the PlantUML arguments, and the source. |
| Check | `make diagrams-check` (`render_diagrams.py --check`) reports, offline, a `.puml` under `docs/` outside a `diagrams/` directory, a URL in a source, a missing or stale SVG, and an SVG without its source. |
| Upgrade | Changing `IMAGE` or `RENDER_ARGS` in the script marks every SVG stale; re-render and commit them together. |
| Diff | `.gitattributes` marks rendered SVGs `linguist-generated`, so GitHub collapses their diffs. |

## Dependency policy

debkit's dependencies stay installable from Debian testing, as txstore's do.

| Rule | Detail |
| -- | -- |
| Floors | Every runtime dependency's lower bound is available in Debian testing (forky until its release, then the next testing). |
| txstore | Pinned below its next minor version; a floor raise follows a txstore change debkit needs → [STORAGE.md](STORAGE.md#maintenance). |
| Python | Every Python version Debian testing ships is supported and in CI. |
| Typing | Stub and typing-only packages are imported only under `TYPE_CHECKING` and stay in the `dev` group. |
| Tests | Run offline from the source distribution, with `pytest` and `moto` as the only test-only packages and no dependence on `addopts` or a coverage plugin. |
| Source distribution | Holds `src`, `tests`, `docs`, `scripts`, the root documents, `LICENSE`, `Makefile`, `.mdformat.toml`, and `uv.lock`, so a distribution build and its tests need no git checkout. |
| CI | The `debian-testing` job runs `.github/debian-test.sh`: the suite on Debian's packaged dependencies; triggers → [quality gates](#quality-gates). |
| CI install | The `debian-testing` job pip installs debkit with no index and txstore from PyPI, hash-checked against `uv.lock` → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Local Debian run | `make debian-test` runs `.github/debian-test.sh` in a throwaway container on the files git tracks or would track, uncommitted edits included. |
| Local Debian prerequisites | `make debian-test` needs git and Docker. |
| Debian image | `make debian-test` reads its image from the `debian-testing` job's `container`, the image's one owner. |

A floor raise names the Debian testing version that satisfies it in the change description.

## Release

`.github/workflows/release.yml` publishes to PyPI with Trusted Publishing; no API token is stored.

| Item | Rule |
| -- | -- |
| Version | `pyproject.toml` `[project].version` and the `README.md` "Current version" line. |
| Version parity | `check_docs.py` fails when the two differ. |
| Changelog | Add each user-visible change as a `Change` and `Migration` row under `## Unreleased`, in the same change → [CHANGELOG.md](CHANGELOG.md). |
| `__version__` | Read from the installed distribution. |
| Version bump | `uv version --bump patch` (or `minor`, `major`), the README line to match, and the `CHANGELOG.md` heading `## Unreleased` renamed to `## <version> - <YYYY-MM-DD>` below a new empty `## Unreleased`. |
| Steps | Version bump → [quality gates](#quality-gates) → merge to `main` → `git tag vX.Y.Z` on `main` → `git push origin vX.Y.Z`. |
| Trigger | Pushing a tag `vX.Y.Z`, with or without a suffix (e.g. `v0.2.0rc1`). |
| Gates | `ci.yml` runs in full before the build. |
| Tag checks | The tagged commit is on `main`, and the tag without its `v` equals the `pyproject.toml` version, or the release stops. |
| Build | sdist and wheel, without the uv cache, by the uv version pinned in `setup-uv`, the same in `ci.yml` and `release.yml`. |
| Build backend | hatchling only from the hash-pinned `.github/build-constraints.txt`; its header holds the refresh command. |
| Build backend floor | `[build-system]` keeps a floor, so a Debian build uses Debian's hatchling. |
| PyPI description | `README.md`, with its relative links rewritten to the tag on GitHub; the repo copy is unchanged. |
| Checks | Run after the artifact upload, so no tool they fetch alters the published files; a failure stops the release. |
| Link check | No relative link is left in the wheel's description. |
| Metadata check | `twine check --strict` passes, with twine pinned in `release.yml`. |
| Smoke test | The wheel, installed alone with its dependencies, imports with `debkit.__version__` equal to the tag version, and `debkit --version` prints it. |
| Stages | TestPyPI, then PyPI, then a GitHub release with the sdist and wheel and a link to the tag's [CHANGELOG.md](CHANGELOG.md). |
| GitHub environments | `testpypi` and `pypi`; `pypi` has a required reviewer, so the PyPI upload waits for approval. |
| Tag ruleset | A repository ruleset limits who creates `v*` tags. |
| Trusted publisher identity | Owner `vinklat`, repo `debkit`, workflow `release.yml`. |
| Trusted publisher on TestPyPI | That identity with environment `testpypi`. |
| Trusted publisher on PyPI | That identity with environment `pypi`. |
