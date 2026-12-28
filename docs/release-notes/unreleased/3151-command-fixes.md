## Fixes

- `health repeats` applies explicit X copy counts to accession-named chromosomes
  with STRkit. `health pgx` counts each reference site once even when PharmCAT
  definitions use lowercase bases.
- Failed reruns of `health smn`, `vcf trio` and `vcf repair --source delly`
  keep the previous reports or indexed VCFs. Delly repair requires a `.vcf.gz`
  or `.vcf.bgz` output.
- `reads merge` detects errors while checking merged alignments and keeps FASTQ
  records separate when a lane lacks its final newline. `reads split` separates
  reads with no run ID from a flowcell named `unknown`.
- `reads extract --region ymt --t2t` realigns mixed references such as
  CHM13v11Y instead of labelling GRCh38 Y coordinates as CHM13 v2.0.
- `vcf index` discards the new index if the input changes during indexing.
  `vcf merge` detects conflicting contig names such as `1` and `chr1` even
  when one header omits the length
  ([#3151, command fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3151)).
