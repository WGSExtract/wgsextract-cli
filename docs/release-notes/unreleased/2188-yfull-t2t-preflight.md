## Changed

- `extract` commands now expand `~` in `--ref` paths (both library directories
  and FASTA files) consistently across preflight and execution
  ([#2188, Classic tasks front and center](https://github.com/WGSExtract/wgsextract-cli/issues/2188)).
- `deps ready` now reports the selected realignment mapper (`bwa` or
  `minimap2`) for `extract y-mt-extract --t2t`, resolving a CRAM's matching
  source FASTA from `--ref` or the configured reference library
  ([#2188, Classic tasks front and center](https://github.com/WGSExtract/wgsextract-cli/issues/2188)).
- Local server preflight (`/estimate`) for `extract/y-mt-extract` now validates
  the installed T2T CHM13 v2.0 reference, source CRAM decoding reference,
  index/sort readiness, Y contig availability, platform compatibility, and
  required realignment mapper before launch
  ([#2188, Classic tasks front and center](https://github.com/WGSExtract/wgsextract-cli/issues/2188)).
