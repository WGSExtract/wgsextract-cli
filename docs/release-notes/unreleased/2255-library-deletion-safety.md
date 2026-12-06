## Fixes

- Hardened confirmed generated-output deletion in the local library server so
  reassigned files retain explicit MyGenomes `lab` provenance across people,
  truncated inventory scans refuse destructive deletion and independently
  protect disk-owned sidecar indexes, and multi-person MyGenomes batch updates
  roll back earlier catalog writes if a later catalog or registry write fails
  ([#2255, library output deletion safety](https://github.com/WGSExtract/wgsextract-cli/issues/2255)).
