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
  (or `just gui-lint` and `just gui-test` from the root). For UI changes,
  restart and verify with `make run BUNDLE=<path>` or `make tauri`.
- For Next UI changes, run `npm --prefix gui/next run format` from the root
  before committing. `just gui-lint` checks formatting, type-aware ESLint,
  Svelte and TypeScript types, duplication (including Svelte), and file size.
  See [Next UI quality checks](devdocs/developer_setup.md#next-ui-quality-checks).
- After changing the Tauri shell or packaging, run `just gui-ci` from the
  root and `make build-tauri` from `gui/` to verify the desktop build.
  For packaging changes, also run `make package` from `gui/` to verify
  installer artifacts.
- Verify interactive and non-interactive behavior for scripts and CLIs.

## TypeScript Standards

- Prefer explicit error handling over non-null assertions and unchecked casts.
- Every user-visible string goes through the localization tables in `resources/BuiltinStrings`.
- After changing an English string, update its translations and run
  `python tools/localization/lint_locales.py --update-source-hashes` from `gui/`.

## App Behavior

- Keep the app-owned `{{bundleWorkspace}}` separate from the movable
  `{{usersWorkspace}}` shared with the CLI. Keep real paths in shared config.
  Never remove user libraries on uninstall without consent.
- Preserve lab input directories, except for required sidecar indexes. Basic
  mode must ignore Advanced-only overrides without resetting saved values
  or changing shared CLI defaults. See [settings](docs/settings.md).
- Redact keys, tokens, and secrets in displayed configuration.
- Behavior must work the same on Windows, macOS, and Linux; platform-specific script folders in bundles are the extension point.

Record user-facing app changes in `docs/changelog/unreleased/` fragments, not
in `docs/CHANGELOG.md`. Split growing files by responsibility; keep duplication
within the lint budget.
