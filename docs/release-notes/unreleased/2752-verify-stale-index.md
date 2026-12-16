## New

- `reads index --verify` and `vcf index --verify` check an existing BAM, CRAM,
  VCF, gVCF, or BCF companion index via file integrity checks, contig/offset
  validation, and bounded random-access probes across up to three contigs,
  refreshing a valid stale index's modification time without rebuilding it
  (pass `--no-touch` to check read-only).
