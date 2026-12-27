## Fixes

- Aligning Ultima reads now fails if the BAM that GATK or `rgatk` writes is cut
  short. It could report success for a BAM, or with `rgatk` or on Windows a CRAM,
  with reads missing
  ([#3099, incomplete alignments](https://github.com/WGSExtract/wgsextract-cli/issues/3099)).
