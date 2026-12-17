## Changed

- Moved managed reference datasets, `ref recheck`, and the `vep` cache commands
  into the new `data` command group
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)), retiring
  the top-level `vep` group and dataset-named `ref <dataset>` subcommands. HTTP
  and MCP use the new operations only (`data/list`, `data/status`, `data/get`,
  `data/check`, `data/remove`, `data/recheck`), and `api.data` exposes `list`,
  `status`, `get`, `check`, `remove`, and `recheck`. Saved jobs and results are
  migrated on disk on first use after upgrade (`MIGRATION_VERSION = 15`); update
  scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `ref <dataset>` (e.g. `ref clinvar`, `ref bootstrap`, `ref aadr`) | `data get <dataset>` / `data/get` |
  | `ref <dataset> --delete` | `data remove <dataset>` / `data/remove` |
  | `ref status --verify-resource <dataset>` | `data check <dataset>` / `data/check` |
  | `ref recheck` | `data recheck` / `data/recheck` |
  | `vep download` | `data get vep` / `data/get` |
  | `vep verify` | `data check vep` / `data/check` |
  | `vep delete` | `data remove vep` / `data/remove` |
  | _(new)_ | `data list` / `data/list`, `data status` / `data/status` |
