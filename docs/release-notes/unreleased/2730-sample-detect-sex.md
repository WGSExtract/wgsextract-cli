## New

- `wgsextract sample detect-sex` (and server operation `sample/detect-sex`)
  screens local indexed BAM/CRAM, indexed single-sample VCF, microarray raw
  data files, and diploid FASTA inputs for sample sex within a bounded budget,
  without building indexes, writing to input or workspace folders, touching
  online-only files or sidecars, or overriding manual declarations
  ([#2730, automatic sample sex detection](https://github.com/WGSExtract/wgsextract-cli/issues/2730)).
- Library inventory now hydrates verified observed sample sex immediately from
  saved whole-file coverage receipts and succeeded `sample/detect-sex` or
  Y-corroborated detailed `info/chip` job receipts, without writing to input
  folders and while keeping manual declarations authoritative.
