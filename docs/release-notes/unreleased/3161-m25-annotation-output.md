## Fixes

- bigWig score annotation now skips paired and single breakend alleles, just as it skips other symbolic structural variants. Small variants in the same record still receive scores.
- `annotate vep --vcf-type auto` now uses small-variant settings for variants called from a BAM or CRAM, even when the alignment filename contains `sv` or `cnv`. Filename-based detection still applies to supplied callsets, and an explicit `--vcf-type` still takes precedence.
