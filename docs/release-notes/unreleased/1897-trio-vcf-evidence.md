## Fixes

- `vcf trio` now rejects incompatible or unverifiable assemblies before merging,
  requires explicit sample names for multi-sample inputs, and excludes failed,
  missing, or low-quality child calls from de novo results and counts
  ([#1897, trio VCF validation](https://github.com/WGSExtract/wgsextract-cli/issues/1897)).
