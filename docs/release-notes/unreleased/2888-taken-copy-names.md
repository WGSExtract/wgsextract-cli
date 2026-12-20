## Fixes

- Library readiness no longer offers a fix that will refuse when a plain VCF's copy names are taken. If `X.vcf.gz` isn't a confirmed copy, it offers a sorted copy only when `X_sorted.vcf.gz` is free; when both names are taken it explains how to make room. A sorted or compressed copy that an earlier job made from the unchanged file now counts as the usable copy ([#2888, fixes that can't run](https://github.com/WGSExtract/wgsextract-cli/issues/2888)).
