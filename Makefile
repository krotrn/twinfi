# Developer shortcuts. Everything here runs without root or WiFi hardware.
#
#   make dev        install the package (editable) + dev tools into the active env
#   make check      lint + type check + tests with coverage (what CI runs)
#   make mutate     which changes to MODULE do its TESTS miss? (see CONTRIBUTING.md)
#
# Tools run as `$(PYTHON) -m <tool>`, so they come from the same environment
# as the code under test (e.g. an activated .venv).
PYTHON ?= python3

.PHONY: dev test coverage mutate lint typecheck lint-ci fmt check gui gui-smoke site clean

# GTK 4 type stubs for checking the GUI (see the "typing" group in pyproject.toml).
GI_STUBS = pygobject-stubs==2.20.0

# uv-managed environments have no pip; use uv when it's available.
dev:
	@if command -v uv >/dev/null 2>&1; then \
		uv sync; \
	else \
		$(PYTHON) -m pip install --upgrade "pip>=25.1" && $(PYTHON) -m pip install -e . --group dev && \
		$(PYTHON) -m pip install --no-deps --config-settings=config=Gtk4,Gdk4 "$(GI_STUBS)"; \
	fi

test:
	$(PYTHON) -m tests.run

coverage: _require-dev
	$(PYTHON) -m tests.run --coverage
	$(PYTHON) -m coverage report

# e.g. make mutate MODULE=twinfi_cli/net/usage.py TESTS=tests.unit.test_usage ARGS="--limit 60"
mutate:
	@test -n "$(MODULE)" && test -n "$(TESTS)" || { echo "Usage: make mutate MODULE=path.py TESTS=tests.unit.test_x [ARGS=...]" >&2; exit 2; }
	$(PYTHON) scripts/mutate.py $(MODULE) $(TESTS) $(ARGS)

lint: _require-dev
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .

# Files and strictness are set in [tool.mypy] and [tool.pyright] in pyproject.toml.
typecheck: _require-dev
	@$(PYTHON) -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('gi-stubs') is None)" 2>/dev/null || \
		{ echo "GTK type stubs missing; run: make dev" >&2; exit 1; }
	$(PYTHON) -m mypy
	$(PYTHON) -m pyright

# Same shellcheck/actionlint versions as CI (needs Docker).
lint-ci:
	docker run --rm -v "$(CURDIR):/mnt:ro" -w /mnt koalaman/shellcheck:v0.11.0 -s sh get.sh twinfi_cli/data/twinfi-sleep twinfi_cli/data/twinfi.runit panel/install.sh tests/runtime/udhcpc.sh
	docker run --rm -v "$(CURDIR):/mnt:ro" -w /mnt koalaman/shellcheck:v0.11.0 -x install.sh scripts/hardware_check.sh packaging/arch/ci-build.sh packaging/arch/ci-repo.sh packaging/deb/ci-build.sh packaging/rpm/ci-build.sh tests/runtime/setup.sh tests/runtime/teardown.sh tests/runtime/installed_files.sh tests/runtime/init/run.sh tests/runtime/init/inside.sh tests/panel/session.sh tests/panel/prepare.sh tests/panel/checks.sh tests/panel/gnome.sh tests/panel/plasma.sh
	docker run --rm -v "$(CURDIR):/repo" -w /repo rhysd/actionlint:1.7.12

fmt: _require-dev
	$(PYTHON) -m ruff format .
	$(PYTHON) -m ruff check --fix .

check: lint typecheck coverage

# Run the desktop app from this checkout. The system Python provides the GTK
# bindings (PyGObject); the app calls the `twinfi` from .venv when it exists.
gui:
	PATH="$(CURDIR)/.venv/bin:$$PATH" /usr/bin/python3 twinfi_gtk.py

# Builds every GUI view on a headless display and saves screenshots.
gui-smoke:
	G_DEBUG=fatal-criticals $(PYTHON) scripts/gui_smoke.py gui-screenshots --jobs 8

# Serves the documentation website at http://127.0.0.1:8000 (needs zensical).
site:
	$(PYTHON) scripts/build_site.py
	zensical serve

clean:
	rm -rf build dist *.egg-info .coverage coverage.xml gui-screenshots site-src site
	find . -name __pycache__ -prune -exec rm -rf {} +

_require-dev:
	@$(PYTHON) -c "import coverage, mypy, pyright, ruff" 2>/dev/null || { \
		echo "Dev tools (ruff, mypy, pyright, coverage) are not installed in $$($(PYTHON) -c 'import sys; print(sys.prefix)')."; \
		echo "Run: make dev"; exit 1; }
