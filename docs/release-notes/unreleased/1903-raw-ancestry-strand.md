## Fixes

- `qc ancestry` now honors declared microarray builds, corrects known
  reverse-strand probes, and skips A/T and C/G sites whose strand
  cannot be verified. Microarray exports write calls containing `N` and
  ambiguous reference fills as no-calls
  ([#1903, microarray strand and no-call handling](https://github.com/WGSExtract/wgsextract-cli/issues/1903)).
