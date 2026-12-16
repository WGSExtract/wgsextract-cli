## Changed

- `tools list` and `tools check` now probe installed tools with up to 8 parallel
  workers, share a single Pixi lockfile pass per run, and emit structured
  progress events as checks complete, cutting tool-inventory check time roughly
  fivefold while preserving deterministic tool order
  ([#2682, parallelize tools list tool probes](https://github.com/WGSExtract/wgsextract-cli/issues/2682)).
