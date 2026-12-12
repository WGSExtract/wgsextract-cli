## Changed

- Use `wgsextract qc vcf --engine variantqc` for the DISCVRSeq HTML report
  or `wgsextract qc vcf --engine granite` for the granite JSON report.
  The default is still `bcftools` statistics. Saved jobs and results are
  migrated on first use after upgrading
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
