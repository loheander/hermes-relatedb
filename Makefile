.PHONY: test sync install deps check-deps index-specs

PLUGIN_NAME := relatedb-memory
# The plugin's runtime dependencies, as in pyproject.toml. Hermes runs the plugin in its own venv.
PLUGIN_DEPS := 'pyyaml>=6.0.1,<7' 'relate-db>=1.6.0,<2' 'fastembed>=0.4.0,<1'
# Python of the Hermes venv; override with HERMES_PYTHON=/path/to/python.
HERMES_PYTHON ?= $(or $(HERMES_HOME),$(HOME)/.hermes)/hermes-agent/venv/bin/python

PLUGIN_FILES := plugin.yaml __init__.py config_schema.py cli.py README.md relatedb_memory skills

test:
	uv run pytest tests/

sync:
	uv sync

install: deps
	@root="$${HERMES_HOME:-$$HOME/.hermes}"; \
	installed=0; \
	for profile in "$$root" "$$root"/profiles/*; do \
		[ -d "$$profile" ] || continue; \
		dest="$$profile/plugins/$(PLUGIN_NAME)"; \
		mkdir -p "$$dest"; \
		rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' $(PLUGIN_FILES) "$$dest/"; \
		echo "Installed $(PLUGIN_NAME) plugin to $$dest"; \
		installed=$$((installed + 1)); \
	done; \
	if [ "$$installed" -eq 0 ]; then \
		echo "No Hermes profile directories found under $$root" >&2; \
		exit 1; \
	fi

# Install the dependencies into the Hermes venv, or print the exact command when that venv is not found.
# Skip with INSTALL_DEPS=0. Never fails the plugin copy.
deps:
	@if [ "$(INSTALL_DEPS)" = "0" ]; then echo "Skipping dependency install (INSTALL_DEPS=0)"; exit 0; fi; \
	py="$(HERMES_PYTHON)"; deps="$(PLUGIN_DEPS)"; \
	if [ -x "$$py" ]; then \
		if command -v uv >/dev/null 2>&1; then cmd="uv pip install --python $$py $$deps"; \
		else cmd="$$py -m pip install $$deps"; fi; \
		echo "Installing plugin dependencies into the Hermes venv: $$cmd"; \
		if ! sh -c "$$cmd"; then echo "Dependency install failed; run it yourself: $$cmd" >&2; fi; \
	else \
		echo "Hermes venv Python not found at $$py." >&2; \
		echo "Install the dependencies into the environment that runs Hermes, for example:" >&2; \
		echo "  uv pip install --python /path/to/hermes/venv/bin/python $$deps" >&2; \
		echo "or set HERMES_PYTHON=/path/to/python and run make deps." >&2; \
	fi

# Check that the Hermes venv can import the dependencies (exit 1 when one is missing).
check-deps:
	@"$(HERMES_PYTHON)" -c "import yaml, relate, fastembed; print('relatedb-memory dependencies present')"

# Build docs/context-graph/ (gitignored, ADR-0015) from docs/adr/, specs/ and the package modules.
index-specs:
	uv run python tools/index_specs.py
