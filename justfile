# Developer shortcuts. Each recipe wraps a Pixi task or command, so `pixi run ...`
# keeps working without just. Run `just` to list recipes.

set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# List recipes
default:
    @just --list --unsorted

# Set up a development machine (Pixi, environments, hooks, checks); see docs/developer_setup.md
[unix]
setup *args:
    ./scripts/dev_setup.sh {{args}}

# Set up a development machine (Pixi, environments, hooks, checks); see docs/developer_setup.md
[windows]
setup *args:
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/dev_setup.ps1 {{args}}

# Install the default and dev Pixi environments
install:
    pixi install
    pixi install -e dev

# Run the CLI, e.g. `just run inspect --input sample.bam`
[positional-arguments]
[unix]
run *args:
    pixi run wgsextract "$@"

# Run the CLI, e.g. `just run inspect --input sample.bam`
[extension(".ps1")]
[positional-arguments]
[script("powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")]
[windows]
run *args:
    pixi run wgsextract @args
    exit $LASTEXITCODE

# Show CLI help
help:
    pixi run wgsextract --help

# Regenerate the committed references and schemas (or check them with --check)
regen *args:
    pixi run python scripts/regen.py {{args}}

# After resolving source conflicts, regenerate and stage generated references
regen-resolve:
    pixi run python scripts/regen.py --resolve

# Unit and integration tests; extra args go to pytest, e.g. `just test -k microarray`
[positional-arguments]
[unix]
test *args:
    pixi run test "$@"

# Unit and integration tests; extra args go to pytest, e.g. `just test -k microarray`
[extension(".ps1")]
[positional-arguments]
[script("powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")]
[windows]
test *args:
    pixi run test @args
    exit $LASTEXITCODE

# CLI smoke tests
smoke:
    pixi run smoke-test

# Ruff, site-source and GitHub Actions checks
lint:
    pixi run lint

# Format with ruff
fmt:
    pixi run format

# mypy on the CLI and repository scripts
typecheck:
    pixi run typecheck

# Retain verified wheels; use --reference to prepare or --link-reference to reuse the host library
[positional-arguments]
[unix]
certify-setup *args:
    pixi run --no-install python scripts/ci_certify_setup.py "$@"

[extension(".ps1")]
[positional-arguments]
[script("powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")]
[windows]
certify-setup *args:
    pixi run --no-install python scripts/ci_certify_setup.py @args
    exit $LASTEXITCODE

# Find a committed branch's likely CI failures before it is pushed or marked ready
[positional-arguments]
[unix]
preflight *args:
    pixi run --no-install -e dev python scripts/ci_preflight.py "$@"

# Find a committed branch's likely CI failures before it is pushed or marked ready
[extension(".ps1")]
[positional-arguments]
[script("powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")]
[windows]
preflight *args:
    pixi run --no-install -e dev python scripts/ci_preflight.py @args
    exit $LASTEXITCODE

# Attest a clean pushed PR head or macOS release tag; use --preflight before a local PR lease
[positional-arguments]
[unix]
certify *args:
    @if [ ! -f .pixi/envs/default/conda-meta/pixi ] || [ ! -x .pixi/envs/default/bin/python ]; then \
        printf '%s\n' 'Missing CI environment: .pixi/envs/default; run pixi install --locked -e default, then just certify-setup -e default' >&2; exit 1; \
    fi
    pixi run --no-install -e default python scripts/ci_certify.py "$@"

[extension(".ps1")]
[positional-arguments]
[script("powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")]
[windows]
certify *args:
    if (!(Test-Path .pixi/envs/default/conda-meta/pixi -PathType Leaf) -or !(Test-Path .pixi/envs/default/python.exe -PathType Leaf)) {
        Write-Error 'Missing CI environment: .pixi/envs/default; run pixi install --locked -e default, then just certify-setup -e default'
        exit 1
    }
    pixi run --no-install -e default python scripts/ci_certify.py @args
    exit $LASTEXITCODE

# Format, lint, typecheck and diff-selected unit/integration tests
check: fmt lint typecheck
    pixi run python scripts/ci_run_tests.py --diff-base origin/main

# Read-only CI checks plus parallel tests and generated small/full-genome integration tests
ci: lint typecheck
    pixi run test -n logical --dist loadgroup --basetemp=out/ci-pytest-tmp
    pixi run test-e2e-fake --basetemp=out/ci-e2e-pytest-tmp

# Check that external tools are installed
deps:
    pixi run deps-check

# Remove gitignored scratch outputs (out/, tmp/)
clean:
    pixi run clean

# WGS Extract app (gui/); see gui/devdocs/developer_setup.md

# Set up the app's toolchain (uv, Node, Rust) and locked dependencies
[unix]
[working-directory("gui")]
gui-setup *args:
    sh scripts/dev_setup.sh {{args}}

# Set up the app's toolchain (uv, Node, Rust) and locked dependencies
[windows]
[working-directory("gui")]
gui-setup *args:
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/dev_setup.ps1 {{args}}

# Check the app's development tools
[working-directory("gui")]
gui-precheck:
    uv run --locked python tools/tasks.py precheck

# The app's formatting, lint, type, size, bundle, locale, and duplication checks
[working-directory("gui")]
gui-lint:
    uv run --locked python tools/tasks.py lint

# The app's TypeScript and Python tooling tests
[working-directory("gui")]
gui-test:
    uv run --locked python tools/tasks.py test

# The app's lint and tests plus native Tauri checks (mirrors GUI CI)
[working-directory("gui")]
gui-ci:
    uv run --locked python tools/tasks.py ci

# Build and serve the app's Web UI in a browser
[working-directory("gui")]
gui-run:
    uv run --locked python tools/tasks.py run web

# Serve the app's Web UI with TypeScript watch and server reload
[working-directory("gui")]
gui-dev *args:
    uv run --locked python tools/tasks.py run dev {{args}}

# Open the app in the system browser with live reload, without building Rust
[working-directory("gui")]
gui-web *args:
    uv run --locked python tools/tasks.py run browser {{args}}

# Run the Tauri desktop app in dev mode
[working-directory("gui")]
gui-tauri:
    uv run --locked python tools/tasks.py run tauri

# Build the Tauri desktop app for this host
[working-directory("gui")]
gui-build-tauri:
    uv run --locked python tools/tasks.py build tauri

# Package the app's installers for this host into gui/out/release/tauri
[working-directory("gui")]
gui-package:
    uv run --locked python tools/tasks.py package tauri

# Serve the UI redesign mockups and save review notes (gui/mockups/README.md)
[unix]
[working-directory("gui")]
mockups *args:
    python3 mockups/serve.py {{args}}

# Serve the UI redesign mockups and save review notes (gui/mockups/README.md)
[windows]
[working-directory("gui")]
mockups *args:
    python mockups/serve.py {{args}}

# Build the desktop and CLI website into site/.
gui-site:
    pixi run --locked -e dev site-build
