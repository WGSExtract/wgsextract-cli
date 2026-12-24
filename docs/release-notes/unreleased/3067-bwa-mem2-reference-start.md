## Fixes

- `wgse-bwa-mem2` 0.5.5, `wgse-bwa-mem3` 0.4.2 in BWA-MEM2 mode and
  the Windows BWA-MEM2 candidate builds fix misplaced reads near the start
  of the first reference sequence. Existing indexes still work. This does
  not update previously installed aligners ([#3067](https://github.com/WGSExtract/wgsextract-cli/issues/3067)).
