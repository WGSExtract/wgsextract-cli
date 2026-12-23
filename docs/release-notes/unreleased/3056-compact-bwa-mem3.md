## New

- `reads align` and `reads realign` can use an optional compact CPU build
  of bwa-mem3 when the standard build needs more RAM than is available.
  It reuses the existing index and writes BWA-compatible records
  ([#3056, compact bwa-mem3](https://github.com/WGSExtract/wgsextract-cli/issues/3056)).
