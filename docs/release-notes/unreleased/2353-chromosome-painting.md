## New

- `ancestry admixture` (Ancestral Roots) can paint the chromosomes:
  `--paint continental` estimates which of seven continental groups each
  stretch of each chromosome copy comes from. It writes
  `<stem>.ancestry.painting.tsv` and draws a karyogram on the card. It needs
  no phasing tool, and works on whole genomes and on microarray kits (at
  coarser resolution). Regions aren't painted: they are too alike to tell
  apart over one stretch of a chromosome
  ([measurements](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/ancestry-painting-v2-options.md)). A BAM/CRAM or gVCF is read through the sample's diploid FASTA,
  which is made first when missing and then reused
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
- `ancestry admixture` also reads a diploid FASTA (`.dfna.gz`) as its input
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
- Chromosome painting uses its own reference file
  (`wgsextract-ancestry-painting-hgdp1kg-v2.npz`, about 33 MB): the
  continental groups' allele frequencies at the base reference's sites, and
  at 1.48M chip sites from gnomAD's phased HGDP+1KG genotypes, so a kit paints
  from hundreds of thousands of sites instead of about 24,000.
  `ref ancestry --install` installs it
  ([#2353, chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2353)).
