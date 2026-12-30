# Desktop development

The root [AGENTS.md](../AGENTS.md) applies here too. Preserve user data and
other contributors' work.

## Compatibility for Shipped Releases

Update all internal call sites and tests together when changing a format, schema,
file layout, or API. Don't add shims for internal renames or unreleased formats.

Keep narrowly scoped, tested migrations for data or settings written by shipped
releases. Write the current format and document which versions need the migration.
Keep the v0.8.8 workspace migrations for direct upgrades from v0.8.5–v0.8.7:
they preserve existing workspace locations, settings, and saved state. Revisit
them when defining the v1.0 upgrade policy. Remove a migration only once direct
upgrades from the affected releases are no longer supported and release notes
document a safe upgrade path.

See [architecture](devdocs/architecture.md) for runtime layers. Keep reusable
logic in shared TypeScript or the Node backend, not the Tauri shell.

## Test Your Work

- Run `make precheck` before installing tools in a fresh worktree. See
  [developer setup](devdocs/developer_setup.md) for `make setup`, Windows
  equivalents and worktree caches. Don't change a user's Cargo config.
- For browser-only changes run `make lint` and `make test` from `gui/`
  (or `just gui-lint` and `just gui-test` from the root); run those rather than
  bare `npm --prefix gui/next run typecheck` in a fresh checkout so Classic
  generates shared server contracts first. For UI changes,
  restart and verify with `make run BUNDLE=<path>` or `make tauri`.
- For Go daemon (`daemon/`) changes, run `go test -trimpath ./...` from
  `daemon/` (pass `-trimpath` on the command line, not in global `GOFLAGS`, so
  red/green replay on older revisions keeps working).
- For Next UI changes, run `npm --prefix gui/next run format` from the root
  before committing; `just gui-lint` runs the
  [Next UI quality checks](devdocs/developer_setup.md#next-ui-quality-checks).
- For responsive layout and UI performance audits against a live `/next/` server,
  run `npm --prefix gui/next run audit:ui -- --url http://127.0.0.1:<port>`
  instead of writing one-off Playwright scripts; use `npm --prefix gui/next run test:browser:fast`
  (or `node --test --test-concurrency=2` on targeted `*.browser.mjs` files) for faster local browser checks.
- After changing the Tauri shell or packaging, run `just gui-ci` from the
  root and `make build-tauri` from `gui/` to verify the desktop build.
  For packaging changes, also run `make package` from `gui/` to verify
  installer artifacts.
- Verify interactive and non-interactive behavior for scripts and CLIs.

## TypeScript Standards

- Prefer explicit error handling over unchecked casts and, outside the Next UI
  (whose lint rejects them), non-null assertions.
- Every user-visible string goes through the localization tables in
  `resources/BuiltinStrings`; update the translations when the English changes.
  Check English UI strings against [docs/ai-isms.md](../docs/ai-isms.md) and
  [docs/terminology.md](../docs/terminology.md) (no app-plumbing words such as
  `CLI`, `job server`, `runtime`, `bundle`, `recipe`, raw `illumina`/`ont`,
  internal op names, policy button phrases, emoji, generic `kit`, combined
  `GRCh37/hg19` forms, or marketing AI-isms).

## App Behavior

- Keep the app-owned `{{bundleWorkspace}}` separate from the movable
  `{{usersWorkspace}}` shared with the CLI. Keep real paths in shared config.
  Never remove user libraries on uninstall without consent.
- Preserve lab input directories, except for required sidecar indexes. Basic
  mode must ignore Advanced-only overrides without resetting saved values
  or changing shared CLI defaults. See [settings](docs/settings.md).
- Redact keys, tokens, and secrets in displayed configuration.
- Behavior must work the same on Windows, macOS, and Linux; platform-specific script folders in bundles are the extension point.
