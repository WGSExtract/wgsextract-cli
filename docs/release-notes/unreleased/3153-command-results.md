## Fixes

- `lineage mt`, `qc contamination` and `qc vcf` no longer report an earlier
  sample's results when a tool writes no new report.
- With atomic outputs enabled, a failed `methylation pileup` rerun keeps the
  previous bedMethyl file, index, summary and optional Parquet table together.
- `lookup gene` counts filter matches beyond the first 5,000 variants.
  `workflow run` recognizes VCF annotations regardless of header attribute
  order and checks for duplicate sample folders before starting a batch.
- CHM13 microarray exports mark low-confidence and absent genotypes in
  imputed VCFs as no-calls. HIrisPlex-S reads the VCF when its index is older
  than the file.
- `inspect` uses the alignment header to rule out a reference from the
  wrong genome build. Library suggestions reflect changes to genotypes even
  when the VCF size and modification time stay the same
  ([#3153, command results](https://github.com/WGSExtract/wgsextract-cli/issues/3153)).
