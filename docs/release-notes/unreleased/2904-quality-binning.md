## New

- `reads bin-quality` rewrites BAM, CRAM or single/paired FASTQ with lossy
  `illumina8`, `rta3` or custom `--bins` quality ranges. It preserves N-base
  qualities, refuses already-binned samples of at least 10,000 quality-bearing
  bases, samples with no quality values, existing outputs and destination
  alignment indexes, and records input digests and sizes in the result manifest.
  CRAM requires a local reference and keeps its version; inputs with float
  auxiliary tags are refused to avoid SAM-text precision loss. Ambiguous single-
  base SAM qualities (`*`, either Q9 or missing) are also refused rather than
  silently losing data. FASTQ requires Phred+33; possible Phred+64 is refused
  only with positive byte-range evidence from at least 10,000 quality-bearing
  bases in each input checked separately. Outputs use BGZF, with threaded codecs
  when bgzip is available, without requiring pysam on Windows. BGZF FASTQ inputs
  default to the same `WGSEv6/` output folder. The `rta3` preset writes the
  NovaSeq sample values Q2/Q11/Q25/Q37 (`#`, `,`, `:`, `F`). Publication also
  supports drives without hard links. See the [quality-binning
  guide](../../quality-binning.md).
