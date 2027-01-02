SHELL := /bin/sh
.DEFAULT_GOAL := help

UV ?= uv
PYTHON ?= $(UV) run python
PLUGIN_OUT ?= dist/plugin

.PHONY: help check static-check lint check-ruff format-check typecheck check-deps check-deadcode check-file-limits check-shell check-workflows check-toml kb-check bench test build plugin-build plugin-verify hooks-install

help:
	@printf '%s\n' \
		'Usage: make <target>' \
		'' \
		'Targets:' \
		'  help              Show this help.' \
		'  check             Run all static analysis checks and KB validation/benchmarks.' \
		'  static-check      Run ruff, ruff format, ty, deptry, vulture, file limits, shellcheck, actionlint, and tombi.' \
		'  lint              Run ruff check, ruff format --check, deptry, vulture, file limits, shellcheck, actionlint, and tombi.' \
		'  format-check      Run ruff format --check across the repository.' \
		'  typecheck         Run strict ty type checking across tools/, scripts/, and tests/.' \
		'  check-deps        Run deptry dependency checks.' \
		'  check-deadcode    Run vulture dead-code detection.' \
		'  check-file-limits Enforce [tool.file_limits] physical line-count limits.' \
		'  check-shell       Run shellcheck on tracked and untracked shell scripts.' \
		'  check-workflows   Run actionlint (with shellcheck) on GitHub Actions workflows.' \
		'  check-toml        Run tombi lint across tracked TOML files.' \
		'  kb-check          Validate KB schema, graph, and build freshness.' \
		'  bench             Run retrieval, diagnosis, impact, and causal path benchmarks.' \
		'  test              Run the unittest suite.' \
		'  build             Rebuild compiled KB artifacts and local FTS5 index.' \
		'  plugin-build      Build the nulz-plugin-kb ZIP archive and SHA256SUMS.txt.' \
		'  plugin-verify     Verify the built nulz.kb plugin archive against nulz-studio-sdk.' \
		'  hooks-install     Install the local pre-commit hooks from .pre-commit-config.yaml.'

check-ruff:
	$(UV) run ruff check .

format-check:
	$(UV) run ruff format --check .

check-deps:
	$(UV) run deptry .

check-deadcode:
	$(UV) run vulture

check-file-limits:
	$(PYTHON) scripts/check_file_limits.py

check-shell:
	@if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then \
		git ls-files --cached --others --exclude-standard -- '*.sh' | while IFS= read -r f; do \
			if [ -f "$$f" ]; then \
				$(UV) run shellcheck "$$f" || exit 1; \
			fi; \
		done; \
	fi

check-workflows:
	$(UV) run actionlint -shellcheck shellcheck

check-toml:
	$(UV) run tombi lint --offline --error-on-warnings

lint: check-ruff format-check check-deps check-deadcode check-file-limits check-shell check-workflows check-toml

typecheck:
	$(UV) run ty check

static-check: lint typecheck

kb-check:
	$(PYTHON) tools/kb.py check

bench:
	$(PYTHON) tools/kb.py bench

test:
	$(PYTHON) -m unittest discover -s tests -v

build:
	$(PYTHON) tools/kb.py build

plugin-build:
	$(PYTHON) scripts/build_plugin_zip.py --output $(PLUGIN_OUT)

plugin-verify:
	NULZ_REQUIRE_STUDIO_SDK=1 $(PYTHON) -m unittest tests/test_studio_plugin.py -v

check: static-check kb-check bench

hooks-install:
	$(UV) run pre-commit install
