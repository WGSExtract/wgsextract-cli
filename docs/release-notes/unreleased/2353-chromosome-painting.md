## New

- `ancestry admixture` (Ancestral Roots) can paint the chromosomes:
  `--paint continental` or `--paint regions` estimates the ancestry of each
  stretch of each chromosome copy. It writes `<stem>.ancestry.painting.tsv`
  and draws a karyogram on the card. It needs no phasing tool or extra
  download, and works on whole genomes and on microarray kits (at coarser
  resolution). A BAM/CRAM or gVCF is read through the sample's diploid FASTA,
  which is made first when missing and then reused
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
- `ancestry admixture` also reads a diploid FASTA (`.dfna.gz`) as its input
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
