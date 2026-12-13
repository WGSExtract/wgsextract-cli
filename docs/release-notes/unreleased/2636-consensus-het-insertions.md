## Fixes

- Extracting a consensus FASTA from a diploid FASTA (`.dfna` / `.dfna.gz`) now
  writes only homozygous insertions, leaving out heterozygous and
  compound-heterozygous insertions
  ([#2636](https://github.com/WGSExtract/wgsextract-cli/issues/2636)).
