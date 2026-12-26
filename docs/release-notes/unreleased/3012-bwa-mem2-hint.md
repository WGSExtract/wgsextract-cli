## Fixes

- `reads align` and `reads realign` no longer suggest setting up bwa-mem2 when
  WGS Extract's own `wgse-bwa` is aligning. It is about as fast as bwa-mem2 or
  faster, and setting up bwa-mem2 would change which alignments
  `--aligner auto` writes
  ([#3012, faster aligners on Mac](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
