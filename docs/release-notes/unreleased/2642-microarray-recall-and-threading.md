## Changed

- Parallel `microarray generate` now replays only narrow lead-in windows around
  high-depth sites (`DP > 255`) and splices updated chromosome VCFs in parallel
  instead of re-calling full chromosomes serially, keeping byte-for-byte
  equivalence with serial calling while preserving multi-core scaling
  ([#2642, microarray recall and pipeline threading](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
- `call impute`, `call phase`, `consensus apply`, `reads index`, `reads subset`,
  `reads unsort`, `reads repair`, and `vcf repair` now pass bounded multi-thread
  options to `bcftools`, `samtools`, and `bgzip` stages, use indexed chromosome
  jumps when available, and avoid unnecessary intermediate files and full-VCF
  passes ([#2642](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
- Concurrent piped `samtools` stages (`view | collate | fastq`, streamed
  realignment, and `fixmate | sort | markdup`) now split the requested thread
  budget across active stages instead of assigning the full thread count to each
  stage ([#2642](https://github.com/WGSExtract/wgsextract-cli/issues/2642)).
