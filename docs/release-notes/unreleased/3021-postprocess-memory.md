## Fixes

- Native DeepVariant 0.4.2 removes the genome-wide parsed-variant buffer from
  gVCF postprocessing. Memory still grows with total serialized CVOs plus the
  largest parsed contig. HG002 chr20 postprocess peak RSS fell from 877,500
  to 824,544 KiB with byte-identical VCF/gVCF. Whole-genome postprocessing
  completed at 3,990,448 KiB peak RSS under a 4 GiB hard cap; reclaim may
  have shaped that measurement. Whole-genome GIAB v4.2.1 scoring gave
  SNP/indel F1 of 0.9964/0.9958 on confident autosomes, after RTG excluded
  five overly complex chr6 regions and skipped 19 problematic truth variants.
  That run used make_examples/inference from the original ARM package and
  postprocess from b0c33fed9; no complete 0.4.2 package has run a genome.
  CLI preflight uses the installed native version: WGS on 0.4.2+ retains a smaller
  gVCF allowance with margin (about 6.5 GiB postprocess plus driver headroom
  for GRCh38), while ONT_R104 and older or unknown versions keep the prior
  estimate until measured.
  Other stages can still require more memory
  ([#3021, Linux ARM64 qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
