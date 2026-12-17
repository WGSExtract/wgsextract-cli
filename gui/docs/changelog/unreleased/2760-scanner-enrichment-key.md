## Fixed

- Keep library scan coalescing, in-memory cache reuse, and warm SSD cache reuse
  consistent across coverage, sex-evidence, and job-lineage enrichments so
  concurrent or cached scans never return a snapshot missing requested sex or
  lineage metadata
  ([#2760](https://github.com/WGSExtract/wgsextract-cli/issues/2760)).
