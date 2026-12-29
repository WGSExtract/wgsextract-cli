## Fixes

- `annotate gerp` and `annotate phylop` no longer add bigWig scores to breakend alleles (such as `A]chr2:20]` or `A.`), which describe structural variants. Small variants in the same record still get scores ([#3161, annotation fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3161)).
- With `--vcf-type auto`, `annotate vep` now uses small-variant settings when it calls variants from a BAM or CRAM, even if the file name contains `sv` or `cnv`. For a VCF or BCF you provide, it still goes by the file name. An explicit `--vcf-type` still wins ([#3161, annotation fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3161)).
