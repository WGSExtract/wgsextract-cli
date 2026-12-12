## Fixes

- `health pgx` now emits haploid `0` reference evidence (and applies haploid
  depth thresholds) on male non-PAR `chrX` loci such as `G6PD` when reading
  reference evidence from `--alignment` or a diploid FASTA (`.dfna.gz`), while
  keeping diploid `0/0` calls on female `chrX` and PAR1/PAR2 and withholding
  non-PAR `chrX` reference evidence with a warning when sample sex is unknown
  ([#2633, male chrX PharmCAT ploidy](https://github.com/WGSExtract/wgsextract-cli/issues/2633)).
