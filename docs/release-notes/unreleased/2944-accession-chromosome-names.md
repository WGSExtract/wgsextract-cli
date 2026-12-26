## Fixes

- Files that name chromosomes by RefSeq or GenBank accession
  (`NC_000001.11`, `CM000663.2`) are now recognized for GRCh37, GRCh38 and
  T2T-CHM13v2.0. Variant calling treats a man's X and Y as haploid and refuses
  unknown sex, as it does for `chrX` and `chrY`, and `microarray make` writes
  a full kit. An alignment with no recognized chromosome is refused instead of
  producing an empty kit
  ([#2944, accession chromosome names](https://github.com/WGSExtract/wgsextract-cli/pull/2944)).
