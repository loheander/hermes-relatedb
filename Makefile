.PHONY: test sync install copy deps check-deps index-specs

PLUGIN_NAME := relatedb-memory
# The plugin's runtime dependencies, as in pyproject.toml (used only with HERMES_PYTHON).
PLUGIN_DEPS := 'pyyaml>=6.0.1,<7' 'relate-db>=1.6.0,<2' 'fastembed>=0.4.0,<1'
# Hermes CLI. Set HERMES_PYTHON=/path/to/python to install into one specific interpreter instead.
HERMES ?= hermes

PLUGIN_FILES := plugin.yaml __init__.py config_schema.py cli.py README.md relatedb_memory skills

test:
	uv run pytest tests/

sync:
	uv sync

install: copy deps

copy:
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

# Install the dependencies. Hermes resolves a plugin's python_dependencies into its own managed
# environment when the plugin is enabled, so `hermes plugins enable` is the install step; it runs
# after the plugin files are copied. A running gateway keeps its old environment until
# `hermes gateway restart`. With HERMES_PYTHON set, install into that interpreter instead.
# Skip with INSTALL_DEPS=0. Never fails the plugin copy.
deps:
	@if [ "$(INSTALL_DEPS)" = "0" ]; then echo "Skipping dependency install (INSTALL_DEPS=0)"; exit 0; fi; \
	deps="$(PLUGIN_DEPS)"; \
	if [ -n "$(HERMES_PYTHON)" ]; then \
		if command -v uv >/dev/null 2>&1; then cmd="uv pip install --python $(HERMES_PYTHON) $$deps"; \
		else cmd="$(HERMES_PYTHON) -m pip install $$deps"; fi; \
		echo "Installing plugin dependencies into $(HERMES_PYTHON): $$cmd"; \
		if ! sh -c "$$cmd"; then echo "Dependency install failed; run it yourself: $$cmd" >&2; fi; \
	elif command -v $(HERMES) >/dev/null 2>&1; then \
		echo "Resolving plugin dependencies through Hermes: $(HERMES) plugins enable $(PLUGIN_NAME)"; \
		if ! $(HERMES) plugins enable $(PLUGIN_NAME); then \
			echo "Dependency install failed; run '$(HERMES) plugins enable $(PLUGIN_NAME)' yourself, then '$(HERMES) pm repair' if it still fails." >&2; \
		fi; \
	else \
		echo "The hermes command was not found." >&2; \
		echo "Run 'hermes plugins enable $(PLUGIN_NAME)' where Hermes is installed, or set HERMES_PYTHON=/path/to/python and run make deps." >&2; \
	fi

# Check that the dependencies resolve (exit 1 when not): an import check with HERMES_PYTHON, else the Hermes plugin doctor.
check-deps:
	@if [ -n "$(HERMES_PYTHON)" ]; then \
		"$(HERMES_PYTHON)" -c "import yaml, relate, fastembed; print('relatedb-memory dependencies present')"; \
	else \
		out=$$($(HERMES) plugins doctor 2>&1); echo "$$out"; \
		if echo "$$out" | grep -q "Unsatisfied Python requirements"; then exit 1; fi; \
	fi

# Build docs/context-graph/ (gitignored, ADR-0015) from docs/adr/, specs/ and the package modules.
index-specs:
	uv run python tools/index_specs.py
