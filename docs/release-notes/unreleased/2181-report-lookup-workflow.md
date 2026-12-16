## Changed

- Reorganised the report, lookup and workflow commands into task-named groups
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)). Options
  and outputs are unchanged. HTTP and MCP use the new names only (replace
  spaces with `/` for HTTP and `_` for MCP). Python operations live in
  `api.report` (`make`, `diff`), `api.lookup` (`variant`, `gene`) and
  `api.workflow` (`run`, `batch`). Saved jobs, manifests and step journals
  are migrated on disk on first use after upgrade; update scripts that invoke
  the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `report` | `report make` |
  | `report-delta` | `report diff` |
  | `lookup` | `lookup variant` |
  | `info gene` | `lookup gene` |
  | `analyze comprehensive` | `workflow run` |
  | `analyze batch-gen` | `workflow batch` |
