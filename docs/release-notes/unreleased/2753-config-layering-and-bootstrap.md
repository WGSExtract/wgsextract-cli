## Fixes

- `data get bootstrap --ref` no longer implicitly writes `reference_library` to
  `config.toml`; pass `--save-config` to persist the bootstrapped library path
  ([#2753, config layering and bootstrap persistence](https://github.com/WGSExtract/wgsextract-cli/issues/2753)).
- When both a legacy per-user `config.toml` and a users-workspace `config.toml`
  exist, the legacy file now layers underneath the workspace file instead of
  shadowing it, and saves target the workspace file; `--config PATH` continues
  to read and save only the specified file
  ([#2753, config layering and bootstrap persistence](https://github.com/WGSExtract/wgsextract-cli/issues/2753)).

## New

- `wgsextract config --show-origin` displays which configuration file supplied
  each effective setting
  ([#2753, config layering and bootstrap persistence](https://github.com/WGSExtract/wgsextract-cli/issues/2753)).
