## Fixes

- On Linux ARM64, `call phase` refuses LongPhase 2.1.1 build `h02b7777_0`
  because its option parser loops indefinitely. This includes automatic
  selection for Nanopore and PacBio reads. Use `--phaser whatshap` to choose
  WhatsHap instead. See [#2971, LongPhase ARM64 option parsing](https://github.com/WGSExtract/wgsextract-cli/issues/2971).
