## Fixes

- `vcf sort` works again with bcftools versions before 1.25, including the
  native Windows ARM64 build. WGS Extract asks bcftools to sort with several
  threads only when the installed version supports it. This also fixes
  `microarray make` with a gVCF and `call phase` with WhatsHap
  ([#3049, sorting on Windows ARM64](https://github.com/WGSExtract/wgsextract-cli/issues/3049)).
