## Changed

- Parallel `microarray generate` now replays deep contigs (`DP > 255`) with
  threaded `bcftools mpileup` and `bcftools annotate`, stream-splices all deep
  chromosome VCFs in parallel with threaded `bgzip`, and merges with threaded
  `bcftools concat`, preserving byte-for-byte equivalence with serial calling
  ([#2642, microarray recall and pipeline threading](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
- `call impute`, `call phase`, `consensus apply`, `reads index`, `reads subset`,
  `reads unsort`, `reads repair`, and `vcf repair` now pass bounded multi-thread
  options to `bcftools`, `samtools`, and `bgzip` stages (reserving each active
  process's main thread), use indexed chromosome jumps when validated and fresh,
  and avoid unnecessary intermediate files and full-VCF passes
  ([#2642](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
- Concurrent piped `samtools` stages (`view | collate | fastq`, streamed
  realignment including its mapper and sorter, and `fixmate | sort | markdup`)
  now split the requested thread budget across all active stages instead of
  assigning the full thread count to each stage
  ([#2642](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
