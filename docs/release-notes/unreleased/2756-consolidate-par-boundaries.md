## Fixes

- Male 23andMe V2 microarray exports now evaluate `chrX` pseudoautosomal
  boundaries in the template's native NCBI36 (hg18) coordinates rather than
  GRCh37, writing all four NCBI36 PAR2 markers as diploid two-letter genotypes
  instead of haploid single-letter calls; consumer microarray RAW parsing also
  leaves `chrX` PAR status unclassified for unknown builds rather than falling
  back to GRCh37, and all six PAR boundary tables now share one authoritative
  definition ([#2756, consolidate PAR boundaries](https://github.com/WGSExtract/wgsextract-cli/issues/2756)).
