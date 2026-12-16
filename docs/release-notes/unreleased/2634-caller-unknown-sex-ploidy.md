## Fixes

- DeepVariant, Clair3 and GATK now refuse sex-dependent variant calling when
  sample sex is `Unknown` instead of silently applying female ploidy (which
  excluded `chrY` and called male non-PAR `chrX` as diploid). Declare sex with
  `library facts set --input FILE --sex Male|Female`, restrict `--region` to
  sex-independent regions (such as autosomes or PARs), or use a sex-independent
  ploidy policy ([#2634, silent female ploidy fallback on Unknown sex](https://github.com/WGSExtract/wgsextract-cli/issues/2634)).
