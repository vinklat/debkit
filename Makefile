# Developer commands and quality gates → SETUP.md#quality-gates.

RUN := uv run --locked
# Markdown that fmt and lint format.
MD_PATHS := *.md docs
# Debian testing until forky releases; then the next testing suite → SETUP.md#dependency-policy.
DEBIAN_IMAGE := debian:forky

.DEFAULT_GOAL := help

.PHONY: help install fmt lint test docs-check diagrams diagrams-check build static check \
	debian-test

help: ## List targets
	@grep -E '^[a-z][a-z0-9_-]*:.*## ' $(MAKEFILE_LIST) \
		| awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

install: ## Sync the virtualenv from uv.lock
	uv sync --locked

# Lint fixes first: they can leave code the formatter changes.
fmt: ## Format Python and Markdown, auto-fix lint
	$(RUN) ruff check --fix .
	$(RUN) ruff format .
	$(RUN) mdformat $(MD_PATHS)

lint: ## Format check (Python, Markdown), lint, strict type check
	$(RUN) ruff format --check .
	$(RUN) mdformat --check $(MD_PATHS)
	$(RUN) ruff check .
	$(RUN) mypy

test: ## Tests with the coverage gate
	$(RUN) pytest --cov

docs-check: ## Contract and docs parity
	$(RUN) python scripts/check_docs.py

diagrams: ## Render stale PlantUML diagrams (needs Docker)
	$(RUN) python scripts/render_diagrams.py

diagrams-check: ## Check diagram SVGs are fresh (offline)
	$(RUN) python scripts/render_diagrams.py --check

# → SETUP.md#release
build: ## Build the sdist and wheel into dist/
	uv build --build-constraints .github/build-constraints.txt --require-hashes

static: lint docs-check diagrams-check build ## Every local gate except tests

check: static test ## Every local gate; CI also runs debian-test

# → SETUP.md#dependency-policy. COPYFILE_DISABLE keeps macOS tar from adding AppleDouble ._* files;
# GNU tar ignores it. -e CI passes CI through when set, so CI-only test rules hold → TESTING.md.
# pipefail fails the run when tar cannot read a listed file; make 3.81 has no .SHELLFLAGS.
debian-test: SHELL := /bin/bash -o pipefail
debian-test: ## The suite on Debian's packaged dependencies (needs git, bash, Docker)
	git ls-files -z --cached --others --exclude-standard | COPYFILE_DISABLE=1 tar -c --null -T - \
		| docker run --rm -i -e CI $(DEBIAN_IMAGE) \
			sh -c 'mkdir /src && cd /src && tar -x && sh .github/debian-test.sh'
