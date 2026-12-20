## New

- `reads bin-quality` rewrites BAM, CRAM or single/paired FASTQ with lossy
  `illumina8`, `rta3` or custom `--bins` quality ranges. It preserves N-base qualities, refuses
  already-binned samples and existing outputs, and records input digests and
  sizes in the result manifest. CRAM requires a local reference and keeps its
  version; FASTQ outputs use BGZF. See the [quality-binning guide](../../quality-binning.md).
