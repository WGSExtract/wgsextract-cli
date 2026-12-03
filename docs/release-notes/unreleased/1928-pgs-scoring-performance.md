## Changed

- `score pgs` now keeps just the calls needed for scoring. Use
  `--pgs-ids PGS000018 PGS000020` to score multiple Catalog IDs with one
  genotype read and separate JSON and TSV reports
  ([#1928, PGS scoring performance](https://github.com/WGSExtract/wgsextract-cli/issues/1928)).
