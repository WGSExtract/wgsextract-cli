## New

- `raw to-fasta` and `raw from-fasta` convert bidirectionally between gVCF/VCF
  and the coordinate-preserving diploid consensus FASTA (`.dfna` / `.dfna.gz`)
  format, encoding heterozygous SNVs (`RYSWKM`), heterozygous deletions
  (`B/D/H/V`), homozygous deletions (`-`), unread bases (`.`), unread reference
  `N`s (`N`), lowercase-anchor trailing `<chrom>_<pos>` insertion contigs, and
  GenBank `[LN=...] [M5=...]` provenance headers
  ([#1850, diploid consensus FASTA (.dfna)](https://github.com/WGSExtract/wgsextract-cli/pull/1850)).
