## Fixes

- `score pgs` now leaves non-diploid reference calls and SNVs at the anchors
  of overlapping variant spans unmatched. Affected scores can have different
  sums, match rates and percentiles. Scoring also refuses known T2T CHM13
  chromosome lengths in VCFs, companion gVCFs and reference FASTAs instead of
  assuming GRCh37 or GRCh38 coordinates
  ([#1898, PGS matching](https://github.com/WGSExtract/wgsextract-cli/issues/1898)).
