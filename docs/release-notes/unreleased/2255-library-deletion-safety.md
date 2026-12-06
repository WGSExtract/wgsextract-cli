## Fixes

- Hardened confirmed generated-output deletion in the local library server so
  reassigned files retain explicit MyGenomes `lab` provenance across people,
  truncated inventory scans and incomplete or unreadable catalog discovery
  refuse destructive deletion and independently protect disk-owned sidecar
  indexes, and multi-person MyGenomes batch updates apply one person at a time
  with load-time conflict checks so partial failures stop in a consistent state
  and report applied and unapplied people
  ([#2255, library output deletion safety](https://github.com/WGSExtract/wgsextract-cli/issues/2255)).
