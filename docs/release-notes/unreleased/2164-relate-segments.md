## New

- `ancestry relate --segments` finds the shared autosomal segments of every
  pair of VCF samples at a local SNP panel (`--segment-sites`), as
  `qc segments` does for one pair. `relate.pairs.tsv` gains each pair's segment
  count, totals and results file, or the reason the pair was skipped, and the
  Result Card links the files
  ([#2164, segments for every pair](https://github.com/WGSExtract/wgsextract-cli/issues/2164)).
