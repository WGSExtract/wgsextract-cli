## Fixes

- `wgse-bwa-mem2` 0.5.5, `wgse-bwa-mem3` 0.4.2 in BWA-MEM2 mode and
  Windows BWA-MEM2 from `windows-tools-17` (x86-64) or the ARM64 candidate
  prerelease fix misplaced reads near the start of the first reference
  sequence. Existing indexes still work. This does not update previously
  installed aligners. `--aligner bwa-mem2` no longer
  uses `wgse-bwa-mem3` before 0.4.2 or Bioconda's `bwa-mem3`, which lack the
  fix, so it can be slower on Linux. Once a fixed aligner is
  installed and fits in memory, rerunning `reads align` or `reads realign` realigns outputs that an affected
  BWA-MEM2 build made. Finished `bwa` and `minimap2` alignments are reused ([#3067](https://github.com/WGSExtract/wgsextract-cli/issues/3067)).
