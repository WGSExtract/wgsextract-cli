## Changed

- Consolidated library management, sample facts and curated example datasets
  into the `library` command group
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)). HTTP and
  MCP use the new operation names only (`library/list`, `library/facts`,
  `library/facts/detect-sex`, `library/examples`, etc.). Python operations live
  in `api.library` (retiring `api.mygenomes`, `api.sample` and `api.examples`).
  Saved jobs, manifests and step journals are migrated on disk on first use
  after upgrade (`MIGRATION_VERSION = 11`); update scripts that invoke the old
  names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `mygenomes list` | `library list` |
  | `mygenomes show` | `library show` |
  | `mygenomes scan` | `library scan` |
  | `mygenomes import` | `library import` |
  | `mygenomes add` | `library add` |
  | `mygenomes remove` | `library remove` |
  | `mygenomes set` | `library set` |
  | `mygenomes migrate` | `library migrate` |
  | `sample show` | `library facts` |
  | `sample set` | `library facts set` |
  | `sample unset` | `library facts unset` |
  | `sample detect-sex` | `library facts detect-sex` |
  | `example-genome list` | `library examples` |
  | `example-genome download` | `library examples --download` |
  | `ref test-genome` | `library examples --test-genome` |
