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
- Chromosome painting on microarray kits uses a new optional chip reference
  (`wgsextract-ancestry-painting-hgdp1kg-v1.npz`, about 83 MB): regional
  allele frequencies at 1.48M chip sites from gnomAD's phased HGDP+1KG
  genotypes, so a kit paints from hundreds of thousands of sites instead of
  about 24,000. `ref ancestry --install` installs it
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
