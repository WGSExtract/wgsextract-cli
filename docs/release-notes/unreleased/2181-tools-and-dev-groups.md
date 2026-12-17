## Changed

- Moved external tool management and model export into the `tools` group and
  developer-only commands into the hidden `dev` group
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)). Options
  and outputs are unchanged. HTTP and MCP use the new names only (`tools/list`,
  `tools/check`, `dev/fake-data`). Python operations are in `api.tools` and
  `api.dev`. Saved jobs and results are migrated on disk on first use after
  upgrade; update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `deps list` | `tools list` |
  | `deps check` | `tools check` |
  | `deps ready` | `tools ready` |
  | `deps install` | `tools install` |
  | `deps uninstall` | `tools remove` |
  | `ref needs` | `tools needs` |
  | `ref clair3-onnx` | `tools model clair3-onnx` |
  | `qc fake-data` | `dev fake-data` |
  | `benchmark` | `dev benchmark` |
