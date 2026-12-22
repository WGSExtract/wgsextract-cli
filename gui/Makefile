.DEFAULT_GOAL := help

PYTHON ?= uv run python
TASKS := $(PYTHON) tools/tasks.py

export BUNDLE PORT RELEASE_DIR

.PHONY: help setup precheck lint test tauri-check ci build build-tauri run dev browser tauri package package-windows-cross clean \
	dup dup-ci cloc site mockups

##@ General

help: ## Show available targets.
	@awk 'BEGIN {FS = ":.*##"} /^##@/ {printf "\n%s\n", substr($$0, 5)} /^[a-zA-Z_-]+:.*##/ {printf "  %-22s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@printf '\n%s\n' 'Set BUNDLE=<path> and PORT=<port> for run/dev. Windows: powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>.'

setup: ## Bootstrap user tools, install locked dependencies, verify and smoke test.
	sh scripts/dev_setup.sh

precheck: ## Check the local development environment.
	$(TASKS) precheck

##@ Develop

run: ## Build and serve the Web UI in a browser (BUNDLE, PORT).
	$(TASKS) run web

dev: ## Serve the Web UI with TypeScript watch and server reload (BUNDLE, PORT).
	$(TASKS) run dev

browser: ## Open the Web UI in a browser with live reload (BUNDLE, PORT).
	$(TASKS) run browser

tauri: ## Run the Tauri desktop app in dev mode.
	$(TASKS) run tauri

build: ## Compile the TypeScript Web UI.
	$(TASKS) build web

build-tauri: ## Build the Tauri desktop app for this host.
	$(TASKS) build tauri

mockups: ## Serve the UI redesign mockups and save review notes (mockups/README.md).
	python3 mockups/serve.py

##@ Quality

lint: ## Typecheck, validate bundles, lint locales and Python, check duplication.
	$(TASKS) lint

test: ## Run TypeScript and Python tooling tests.
	$(TASKS) test

tauri-check: ## Run Tauri unit tests and Clippy (requires the native build prerequisites).
	$(TASKS) tauri-check

ci: ## Run lint, tests and Tauri checks.
	$(TASKS) ci

dup: ## Duplication report with HTML output in out/jscpd/.
	npx --prefix app jscpd --config .jscpd.json .

dup-ci: ## Duplication check with console-only output.
	npx --prefix app jscpd --config .jscpd.json --reporters console .

cloc: ## Count lines of code, excluding gitignored files.
	cloc --vcs=git .

##@ Release

package: ## Build Tauri distributables for this host into out/release/tauri.
	$(TASKS) package tauri

package-windows-cross: ## Cross-build the Windows NSIS installer from macOS/Linux.
	$(TASKS) package tauri-windows-cross

site: ## Build the desktop and CLI website into ../site/.
	cd .. && pixi run --locked -e dev site-build

clean: ## Remove TypeScript, Tauri, and release build outputs.
	$(TASKS) clean
