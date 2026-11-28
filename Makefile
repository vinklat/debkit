# Developer commands and quality gates → SETUP.md#quality-gates.

RUN := uv run --locked
# Markdown that fmt and lint format.
MD_PATHS := *.md docs
# The first token of the debian-testing job's container in .github/workflows/ci.yml, its one
# owner, so a trailing comment or quotes do not reach docker; empty without it.
DEBIAN_IMAGE = $(subst ",,$(shell sed -n \
	'/^  debian-testing:/,/^  [a-z]/s/^    container: *\([^ {][^ ]*\).*/\1/p' \
	.github/workflows/ci.yml 2>/dev/null))

.DEFAULT_GOAL := help

# check_docs.py reports a documented target missing here.
.PHONY: help install fmt lint test docs-check diagrams diagrams-check build static check \
	debian-test

# The grep pattern, which skips `name:=` assignments, equals MAKE_TARGET_RE in check_docs.py.
help: ## List targets
	@grep -E '^[a-z][a-z0-9_-]*:+([^:=].*)?## ' $(MAKEFILE_LIST) \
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
	$(if $(filter 1,$(words $(DEBIAN_IMAGE))),,\
		$(error expected one debian-testing container in .github/workflows/ci.yml))
	git ls-files -z --cached --others --exclude-standard | COPYFILE_DISABLE=1 tar -c --null -T - \
		| docker run --rm -i $(DEBIAN_IMAGE) \
			sh -c 'mkdir /src && cd /src && tar -x && sh .github/debian-test.sh'
