# Developer commands and quality gates → SETUP.md#quality-gates.

RUN := uv run --locked
# The debian-testing job's container in .github/workflows/ci.yml; check_docs.py reports a mismatch.
DEBIAN_IMAGE := debian:forky

.PHONY: help install fmt lint test docs-check diagrams diagrams-check build static check \
	debian-test

# The target name pattern equals MAKE_NAME in scripts/check_docs.py.
help: ## List targets
	@grep -E '^[a-z][a-z0-9_-]*:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

install: ## Sync the virtualenv from uv.lock
	uv sync --locked

# Lint fixes first: they can leave code the formatter changes. mdformat reads .mdformat.toml.
fmt: ## Format Python and Markdown (root and docs/), auto-fix lint
	$(RUN) ruff check --fix .
	$(RUN) ruff format .
	$(RUN) mdformat *.md docs

lint: ## Format check (Python, Markdown), lint, strict type check
	$(RUN) ruff format --check .
	$(RUN) mdformat --check *.md docs
	$(RUN) ruff check .
	$(RUN) mypy

test: ## Tests with the coverage gate; missing binaries skip outside CI
	$(RUN) pytest --cov

docs-check: ## Contract and docs parity
	$(RUN) python scripts/check_docs.py

diagrams: ## Render stale PlantUML diagrams (needs Docker)
	$(RUN) python scripts/render_diagrams.py

diagrams-check: ## Check diagram SVGs are fresh (offline)
	$(RUN) python scripts/render_diagrams.py --check

build: ## Build the sdist and wheel into dist/
	uv build

static: lint docs-check diagrams-check build ## Every gate except tests

check: static test ## Every quality gate

# Copies the files git tracks or would track, uncommitted edits included. COPYFILE_DISABLE keeps
# macOS tar from adding AppleDouble ._* files; GNU tar ignores it.
debian-test: ## The CI debian-testing job in a throwaway container (needs Docker)
	git ls-files -z --cached --others --exclude-standard | COPYFILE_DISABLE=1 tar -c --null -T - \
		| docker run --rm -i $(DEBIAN_IMAGE) \
			sh -c 'mkdir /src && cd /src && tar -x && sh .github/debian-test.sh'
