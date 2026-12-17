## Changed

- Consolidated the `ref` reference-genome management verbs
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)). HTTP and
  MCP use the new operation names only (`ref/list`, `ref/get`, `ref/remove`,
  `ref/index`, `ref/check`), and `api.ref` exposes `list`, `get`, `remove`,
  `index`, and `check`. Saved jobs and results are migrated on disk on first use
  after upgrade; update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `ref library --list` / `ref/library-list` | `ref list` / `ref/list` |
  | `ref library --install <code>` | `ref get <code>` / `ref/get` |
  | `ref download --url <url> --out <path>` | `ref get --url <url> --out <path>` (CLI only) |
  | `ref library --delete <code>` / `ref/library-delete` | `ref remove <code>` / `ref/remove` |
  | `ref dense-sa` | `ref index --dense-sa` |
  | `ref verify` | `ref check` |
  | `ref count-ns` | `ref check --count-ns` |
