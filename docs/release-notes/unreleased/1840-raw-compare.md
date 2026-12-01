## New

- `microarray compare` compares two consumer microarray RAW genotype files
  (23andMe, AncestryDNA, MyHeritage, FTDNA, LivingDNA, plain text, `.gz`, or
  `.zip`), reconciling explicit XY PAR (`25`/`XY`) against PAR probes lumped
  into `X` as diploid `XY` while evaluating male non-PAR `X`, `Y`, and `MT` as
  haploid; writes `<stem1>_vs_<stem2>_mismatches.tsv` and (unless `--no-html`)
  a standalone HTML report, showing mismatches inline only when fewer than 100
  ([#1840, pairwise microarray RAW file compare](https://github.com/WGSExtract/wgsextract-cli/pull/1840)).
