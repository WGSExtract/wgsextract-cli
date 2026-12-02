## Fixes

- Downloads without a publisher or catalog checksum now warn that the first
  copy is not independently verified. They record its SHA-256, size and
  available ETag in a `.download.json` manifest beside the file and reject
  different bytes on later downloads to the same destination. PharmGKB keeps
  digests for its two source archives and for its installed table and index.
  gnomAD and
  other annotations check recorded digests offline before using the data
  and its index. SpliceAI also checks its digest before rebuilding a missing
  index. A cancelled or failed genome install does not pin unvalidated bytes,
  and deleting a genome removes its download records.
  gnomAD resumes existing partial downloads and keeps the installed data and
  its checksum together if a replacement fails or is cancelled.
  Explicit updates of catalogued mutable sources such as ClinVar
  and UCSC gene maps can record a new digest with a warning. For other source
  changes you have confirmed, use a new destination or explicitly remove the
  old download manifest.
  ([#1901, downloads without checksums](https://github.com/WGSExtract/wgsextract-cli/issues/1901))
