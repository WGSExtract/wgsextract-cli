## Fixes

- Native DeepVariant 0.4.2 removes the genome-wide parsed-variant buffer from
  gVCF postprocessing. Memory still grows with total serialized CVOs plus the
  largest parsed contig. HG002 chr20 postprocess peak RSS fell from 877,500
  to 824,544 KiB with byte-identical VCF/gVCF. Whole-genome postprocessing
  completed at 3,990,448 KiB peak RSS under a 4 GiB hard cap; reclaim may
  have shaped that measurement. Whole-genome GIAB v4.2.1 scoring gave
  SNP/indel F1 of 0.9964/0.9958 on confident autosomes.
  The CLI preflight estimate is unchanged for now;
  this does not yet establish support for whole genomes on 16 GB machines
  ([#3021, Linux ARM64 qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
