## Changed

- Updated Classic page manifests and the New UI catalog, guided views, batch
  analyses, job result readers and translations to use the reorganised
  `ancestry`, `lineage`, `health` and `reads` CLI commands and `/v1/ops/...`
  operation names
  ([#2181, CLI and API reorganisation](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  Saved job records and result manifests on disk are migrated automatically
  once when the local server starts after upgrade.
