## New

- `lineage mt` now predicts mtDNA haplogroups locally from consumer microarray
  RAW files using Haplogrep 3 native HSD `Range` scoring against the bundled
  rCRS, without needing a reference FASTA, `samtools`, or `bcftools`. Both
  `lineage y` and `lineage mt` warn that microarray RAW result files contain
  far fewer Y-DNA and mtDNA markers than whole-genome sequencing
  ([#2165, microarray lineage](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
