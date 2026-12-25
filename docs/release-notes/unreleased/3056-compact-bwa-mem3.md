## New

- `reads align` and `reads realign` can use an optional compact CPU build
  of bwa-mem3 when the standard build needs more RAM than is available.
  No package has been published. [Build it or stage a Conda package](https://github.com/WGSExtract/wgsextract-cli/blob/main/native/bwa-mem3/compact/README.md)
  for Linux x86-64, Linux ARM64 or Apple silicon and put
  `wgse-bwa-mem3-compact` on `PATH`. It reuses the existing index and
  writes BWA-compatible records
  ([#3056, compact bwa-mem3](https://github.com/WGSExtract/wgsextract-cli/issues/3056)).
