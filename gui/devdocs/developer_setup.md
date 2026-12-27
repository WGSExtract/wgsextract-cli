# Developer setup

The app lives in the `gui/` folder of the wgsextract-cli repository. Clone it,
then run one command from `gui/` (or `just gui-setup` from the root):

```sh
git clone https://github.com/WGSExtract/wgsextract-cli.git
cd wgsextract-cli/gui
make setup
```

On Linux/macOS without `make`, use `sh scripts/dev_setup.sh` instead.
On Windows, use **Windows PowerShell 5.1**, not WSL:

```powershell
git clone https://github.com/WGSExtract/wgsextract-cli.git
cd wgsextract-cli\gui
powershell -ExecutionPolicy Bypass -File .\make.ps1 setup
```

## What setup does

- Installs missing **user-level** uv, Node.js (22+; bootstraps 24.24.0), and
  Rust/Cargo (minimal stable toolchain). uv supplies Python 3.13+ when needed.
  Node archives are verified against the publisher's
  [SHA-256 checksums](https://nodejs.org/dist/v24.24.0/SHASUMS256.txt).
  Setup keeps existing Node 22+ installations. If you use Node 24 older than
  24.22.3, upgrade it to 24.24.0: those older releases can crash development
  HTTP probes with an uncaught `setTypeOfService` error. Node 22 is unaffected.
- Runs `uv sync --locked` and installs the locked npm dependencies in `app/`
  and `next/`; does not rewrite lockfiles.
- Checks tool versions (including the Go version declared in `daemon/go.mod`,
  currently 1.27.0 or newer, to build `wgsextractd`, unless a prebuilt daemon
  is supplied via `WGSEXTRACTD_BIN`; `pixi install -e dev` at the repository
  root provides Go, and `just gui-setup`, GUI tasks and the `gui-lint`
  pre-commit hook automatically fall back to `.pixi/envs/dev` whenever `go` is
  missing from `PATH` or older than `daemon/go.mod` without needing
  `pixi run -e dev`, or install standalone Go from [go.dev/dl](https://go.dev/dl/))
  and locked Cargo metadata, compiles TypeScript, starts the real GitHelper
  server on an ephemeral loopback port, verifies HTTP 200, and stops it. Smoke
  children use a private app-support container under `tmp/dev-setup/`, removed
  afterward; existing GUI sessions are untouched. The smoke log is in
  `tmp/dev-setup/smoke.log`.
- Advises about GitHub CLI authentication and an optional AI-agent CLI. It does
  **not** install or authenticate these, or change your Git identity.

Safe to rerun. Open a **new terminal** if prompted: setup persists user tool
directories for future terminals, but cannot change its parent's PATH.
The notice appears when tools or persisted shell/PATH settings changed, or the
invoking terminal cannot find uv, Node, or Cargo. This includes an unchanged rerun
in the same terminal after installing a missing system prerequisite.
On Windows, a pre-existing machine-wide Node can shadow the user-installed Node
in a new terminal. Setup warns if that Node is older: remove or upgrade it, or
reorder PATH so the printed setup directory comes first. The warning includes a
session-only PATH command; setup never changes the machine PATH or execution policy.
Existing Bash login profiles (`.bash_profile` / `.bash_login`) are updated too.
Downloads/installers are from the tools' official HTTPS endpoints; review the
scripts before running if your organization requires approval.

Skip only the quick smoke check with `sh scripts/dev_setup.sh --skip-smoke` or
`powershell -ExecutionPolicy Bypass -File scripts\dev_setup.ps1 -SkipSmoke`.
For browser-only work, add `--web-only` / `-WebOnly` to waive desktop prerequisite
checks (Rust is still installed). Default setup exits nonzero if desktop system
prerequisites are missing, after preparing the Web UI.

### Repeated local GUI checks

The GUI pre-commit hook runs `tools/tasks.py lint-cached --files` with the changed
files. Prettier and typed ESLint check only those Next UI files. The app build,
whole-app type checks and bundle validation run when the change can affect them.
Locale, label, Ruff and duplication checks still cover the whole GUI. Changes under
`docs/`, `devdocs/` and `mockups/` skip these checks. Changing a lint, type or
package configuration file, or many Next UI files at once, runs every check.

A type change can break a typed ESLint rule in a file you didn't edit. The hook
doesn't look there, so run `just gui-lint` before opening a PR; GUI CI does too.

Without `--files`, `tools/tasks.py lint-cached` keeps every quality
check, but reuses Next UI ESLint results when the complete GUI type/configuration
sources and installed dependency bytes are unchanged. Shared/generated type
changes invalidate the whole typed-lint cache, not just the edited file. Linked
code or dependency inputs fall back to a complete uncached check.

`make lint`, `just gui-lint`, `npm --prefix gui/next run lint` and GUI CI keep
running the full uncached lint command. To use the local cache explicitly, run
`npm --prefix gui/next run lint:cached`. Cache files stay in the checkout's ignored
`out/gui-lint/` directory; removing that directory only makes the next local run
cold. No global npm or user configuration is changed.

## Several worktrees on one machine

Each branch can have its own worktree of the repository, so work in progress on
one branch never spills into another. From the repository root (not `gui/`), run
`git worktree add ../wgsextract-cli-my-change -b my-change`, then run
`just gui-setup` from the new worktree's root. Setup in a new worktree
reuses the per-user toolchains and does not reinstall them. What each worktree does
repeat:

- `npm ci` into its own `app/node_modules` and `next/node_modules`, from npm's shared download cache.
- The first `make build-tauri` or `make tauri`, which compiles the Rust shell and
  its several hundred crates into that worktree's `target/` directory.

The bundled Node runtime the desktop build ships is downloaded once per user, to
`~/Library/Caches/wgsextract-gui-dev` (macOS), `%LOCALAPPDATA%\wgsextract-gui-dev\Cache`
(Windows), or `$XDG_CACHE_HOME/wgsextract-gui-dev` (Linux, default `~/.cache`).

To avoid recompiling the same crates in every worktree, set up
[sccache](https://github.com/mozilla/sccache) once. It caches compiled crates per
user, so a new worktree's first desktop build reuses them:

```sh
cargo install sccache --locked
```

Then add this to Cargo's user config, `~/.cargo/config.toml`
(`%USERPROFILE%\.cargo\config.toml` on Windows; if a file named just `config`
exists there, Cargo reads that one instead, so edit it):

```toml
[build]
rustc-wrapper = "sccache"
```

sccache's cache keys include absolute paths, so a crate compiled in one worktree
only matches in another once each worktree's root, or a folder above them all, is
listed in `basedirs` in
sccache's config file (`~/.config/sccache/config` on Linux,
`~/Library/Application Support/Mozilla.sccache/config` on macOS,
`%APPDATA%\Mozilla\sccache\config\config` on Windows; see
[sccache's configuration](https://github.com/mozilla/sccache/blob/main/docs/Configuration.md)):

```toml
basedirs = ['/home/<user>/src']
```

On Windows, write the path in single quotes, which TOML takes literally; in double
quotes each backslash must be doubled:

```toml
basedirs = ['C:\Users\<user>\src']
```

`SCCACHE_BASEDIRS`, if set, replaces this list. Setup prints an advisory with the
line to add until both are configured, and says so if sccache's config isn't
valid TOML. Pointing every worktree at one
shared `target-dir` instead is not recommended: Cargo locks the directory, so
builds in different worktrees wait on each other, and alternating branches with
different dependencies rebuilds them anyway.

Most changes don't need a desktop build at all. Changes to TypeScript, bundles, and
localized strings are checked with `make lint`, `make test`, and `make dev`; build the
desktop app only after changing the Tauri shell or packaging.

Run `make tauri-check` for Tauri unit tests and strict Clippy without packaging
the app. It needs the native prerequisites below and the Clippy component
(`rustup component add clippy`). `make ci` (or `just gui-ci` from the root) runs
all checks; for browser-only work use `make lint` and `make test` instead.

## Manual prerequisites

Setup never runs sudo, elevates, or installs system packages.
You need Git and a network connection. Linux/macOS also need curl, tar, and a
SHA-256 tool (`sha256sum` or macOS `shasum`).

- **Debian/Ubuntu:** an administrator runs
  `sudo apt-get update && sudo apt-get install build-essential pkg-config libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev patchelf`.
- **Fedora:** an administrator runs
  `sudo dnf install gcc gcc-c++ make pkgconf-pkg-config webkit2gtk4.1-devel gtk3-devel libappindicator-gtk3-devel librsvg2-devel patchelf`.
- **macOS:** `xcode-select --install`, and accept the Command Line Tools dialog.
  Signing/notarization credentials are unnecessary for ordinary development.
- **Windows:** [Git for Windows](https://git-scm.com/download/win),
  [Visual Studio Build Tools](https://visualstudio.microsoft.com/visual-cpp-build-tools/)
  with **Desktop development with C++** and a Windows 10/11 SDK, and
  [WebView2 Evergreen Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)
  (normally included with Windows 11). These may require an administrator.
  Setup checks SDK UM/UCRT libraries separately from the C++ compiler component.

The script detects missing desktop prerequisites and prints installation
instructions; see also the [Tauri prerequisite guide](https://v2.tauri.app/start/prerequisites/).

There is **no required sibling wgsextract-cli checkout** for UI development.
Start with `examples/GitHelper`, which uses Git already on PATH. The default
WGSExtract bundle's genome actions have separate CLI/runtime/data requirements;
install those through its documented bundle setup when you need that workflow.
Developer setup does not download genomes or run extraction.

## Change → check → PR

```sh
git switch -c my-change
make dev BUNDLE=examples/GitHelper
# Open http://127.0.0.1:8787. Edit a bundle page or a localized string.
# Stop the server with Ctrl-C before running the checks.
make lint
make test
git add <the-files-you-changed>
git commit -m "Describe the change"
git push -u origin my-change
gh pr create --fill
```

Windows: replace each `make <target>` with
`powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>`.
For example:

```powershell
powershell -ExecutionPolicy Bypass -File .\make.ps1 dev BUNDLE=examples/GitHelper
powershell -ExecutionPolicy Bypass -File .\make.ps1 lint
powershell -ExecutionPolicy Bypass -File .\make.ps1 test
```

`dev` runs the TypeScript watcher and reloadable server on all three platforms.
Use Ctrl-C to stop both. The process-scoped execution-policy bypass is required
on fresh Windows clients where the default policy is Restricted.

To work on the GUI and the CLI together, serve the WGSExtract bundle with its CLI
running from this checkout (after `pixi install` at the repository root), so a
browser refresh picks up edits to both. Run these from `gui/`, like the
commands above:

```sh
sh scripts/dev-checkout-cli.sh            # Linux/macOS
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev-checkout-cli.ps1
```

It uses your normal users workspace and settings. The repository's
`.claude/launch.json` starts either script in the Claude desktop app's browser
pane (`wgsextract-gui-dev` on Windows, `wgsextract-gui-dev-posix` elsewhere).

After building the Web UI, run the desktop interaction checks from `gui/`:

```sh
node app/scripts/verify-desktop-interactions.mjs --out out/desktop-interactions
```

The script uses Playwright Chromium, or a local browser specified with
`--chromium PATH`. It runs against an isolated local workspace and saves
screenshots of the resized output pane, update retry, setup confirmation,
and keyboard focus in the initial Setup and action confirmation dialogs.

For the network consent tests in `make test`, install the pinned Chromium with
`npm --prefix app exec -- playwright install chromium` from `gui/`. The tests
prefer Playwright's headless shell for faster startup; a full Chromium install
is a fallback when the shell is not installed.

For a race between saves, restarts or a bundle switch, write the regression with
`exploreSchedules` from `app/tests/support/schedule.mjs` rather than with sleeps.
The scenario holds the replies of its fake seams, and the harness runs every
ordering of them for up to three operations. Revert the fix once to check that
the test fails.

Edit the desktop styles in `app/web/styles/`. The build joins these files in
the cascade order listed in `app/scripts/web-styles.mjs`. `make dev` and
`make tauri` rebuild the generated `app/web/styles.css` on edits.

For a fork, push to your fork and open a PR against `WGSExtract/wgsextract-cli`.
The repository's pre-commit hooks (installed by the root's developer setup,
`docs/developer_setup.md`) scan staged changes for secrets and lint the
changed `gui/` files; CI (`.github/workflows/gui-*.yml`) runs lint and tests on
every platform. Run `make build-tauri` after changing the Tauri shell or
packaging. `make tauri` runs the desktop UI.

### Next UI quality checks

After `npm ci` in `gui/next/`, run `npm --prefix gui/next run format` from the
repository root before committing. This also formats the Learn lesson templates.
`just gui-lint` and GUI CI run these checks; the `gui-lint` pre-commit hook
[narrows them to the changed files](#repeated-local-gui-checks):

| Check | Command from `gui/` |
| --- | --- |
| Prettier and Svelte formatting | `npm --prefix next run format:check` |
| Type-aware ESLint for Svelte and TypeScript | `npm --prefix next run lint` |
| Svelte and TypeScript test types | `npm --prefix next run typecheck` |
| Copy/paste detection, including `.svelte` | `npx --prefix app jscpd --config .jscpd.json --reporters console .` |

The New UI uses TypeScript 6 because `svelte-check` and type-aware ESLint
need the JavaScript compiler API. Classic uses TypeScript 7 for its `tsc`
build. Both extend `gui/tsconfig.base.json`.

The duplication check looks for matching blocks of at least 25 lines and
70 tokens, with a 0.5% GUI-wide duplication budget.

To omit the one-time formatting commit from blame locally, run
`git config blame.ignoreRevsFile .git-blame-ignore-revs` from the repository root.

For adjacent additions to `resources/BuiltinStrings`, use the optional local
[key-aware locale merge driver](../../docs/developer_setup.md#merging-builtinstrings-locale-tables-locally)
registered by the root `just setup`. This does not change how the app loads
translations or how CI validates them.

### Next UI browser tests

Run these from `gui/next/` after `npm ci`:

```sh
npx playwright install chromium
npm run test:browser
npx playwright install webkit
npm run test:browser:webkit
```

Both npm scripts run the same tests serially against a local preview with
synthetic data. GUI CI splits the Chromium run across two runners with Node's
`--test-shard`. To reproduce one shard, pass the option before the file
pattern, because Node ignores it after the pattern:

```sh
node --test --test-concurrency=1 --test-shard=1/2 "tests/*.browser.mjs"
```

If Linux browser libraries are missing, use a Playwright-supported
host such as Ubuntu 24.04; on a hosted Ubuntu runner, provision WebKit with
`npx playwright install --with-deps webkit`. Playwright WebKit can catch
engine-specific UI issues, but it does not replace testing the packaged Tauri
app in WebKitGTK or WKWebView.

On Linux, if the host cannot launch WebKit, use the matching official Playwright
Docker image. Run `npm ci` in `gui/next/` on the host first, then run these
commands from the repository root:

```sh
version=$(cd gui/next && npx playwright --version)
version=${version#Version }
mkdir -p out/webkit/docker-home out/webkit/docker-tmp
docker run --rm --init --network none --cpus 2 --memory 4g \
  --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$PWD,dst=/workspace" \
  --workdir /workspace/gui/next \
  --env HOME=/workspace/out/webkit/docker-home \
  --env TMPDIR=/workspace/out/webkit/docker-tmp \
  "mcr.microsoft.com/playwright:v${version}-noble" \
  npm run test:browser:webkit
```

Docker may download the image before starting the container; the tests themselves
need only the container's loopback interface.

## Make an AI-directed change

Install and authenticate your preferred agent CLI using its official instructions.
Run it from this repository so it reads `AGENTS.md` / `CLAUDE.md`.
Pick an issue from the
[good-first-issue list](https://github.com/WGSExtract/wgsextract-cli/labels/good%20first%20issue)
and give it a bounded request, for example:

> Fix #N. Read the issue and repository instructions, confirm the behavior,
> implement the acceptance criteria with a regression test, run `make lint` and
> `make test`, and open a PR. Do not merge. Summarize the checks and any limitations.

Review the diff, try the change yourself, and wait for CI before requesting review.
The Developer setup CI matrix exercises this setup on fresh Ubuntu, macOS, and
Windows runners without tool-setup actions, including reruns, a new-shell PATH
check, and a debug desktop build. Hosted runners supply the OS-level prerequisites;
the script itself never installs those.
