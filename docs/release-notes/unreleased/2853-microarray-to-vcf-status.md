## Fixes

- `microarray to-vcf` now names the reference FASTA replaced by the packaged reference-base table when samtools is missing, preserves template masking reasons through liftover, and reports non-primary contigs as `invalid_coordinate` rather than `unknown_ref` ([#2853, export warning and masking reasons](https://github.com/WGSExtract/wgsextract-cli/issues/2853)).
