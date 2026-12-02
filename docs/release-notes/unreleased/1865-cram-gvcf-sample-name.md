## Fixes

- `vcf call` now keeps the sample name and sex-specific ploidy when writing
  gVCF evidence from a CRAM with spaces in its sample name or path.
  Pipeline errors report the failed stage instead of secondary pipe errors
  ([#1865, CRAM gVCF calling](https://github.com/WGSExtract/wgsextract-cli/issues/1865)).
