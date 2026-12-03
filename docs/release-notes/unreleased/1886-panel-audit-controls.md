## New

- `panel audit --sex male` (or `female`) enables chrX calibration on VCFs
  without a calling-policy header. Panels can exclude additional genes from
  matched controls with `calibration.exclude_genes` and limit small-variant
  burden per gene with `dosage.max_gene_weight`
  ([#1886, panel audit options](https://github.com/WGSExtract/wgsextract-cli/issues/1886)).
