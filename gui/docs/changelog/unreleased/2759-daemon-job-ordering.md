## Fixed

- Desktop daemon job listings, history pruning, guided saved-result lookups,
  coverage enrichment, and sex enrichment now order jobs using a persisted
  monotonic admission and completion sequence instead of whole-second
  timestamps and random IDs, so jobs created or finished within the same
  second or across a backward clock step stay in exact order across restarts
  ([#2759](https://github.com/WGSExtract/wgsextract-cli/issues/2759)).
