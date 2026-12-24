## Fixes

- Native DeepVariant 0.4.2 removes the genome-wide parsed-variant buffer from
  gVCF postprocessing. Memory still grows with total serialized CVOs plus the
  largest parsed contig. HG002 chr20 postprocess peak RSS fell from 877,500
  to 824,544 KiB with byte-identical VCF/gVCF; whole-genome proof is pending.
  CLI preflight keeps its conservative gVCF allowance pending those results;
  this does not yet establish support for whole genomes on 16 GB machines
  ([#3021, Linux ARM64 qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
