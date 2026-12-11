## Changed

- `microarray` on CHM13 input accepts the official `chm13v2.0.fa.gz`, whose
  chrY PARs aren't masked, as well as the masked-Y analysis set. The CRAM or
  BAM must use the same chrY as the reference. On the unmasked release the
  pseudoautosomal (PAR) sites, and their I/D probes, are no-calls: a male's PAR alleles split between
  chrX and chrY there, so chrX alone gets heterozygotes wrong. Use the
  masked-Y set for PAR genotypes. Earlier CHM13 builds with another chrY are
  still refused
  ([#2609, missing hg18ToHg19 chain on a GRCh37 run](https://github.com/WGSExtract/wgsextract-cli/issues/2609)).
- The CHM13 site map is rebuilt with reference bootstrap v1's Ensembl chains
  in place of UCSC's, and with 23andMe v2 on Build 36: 2,991,181 sites.
