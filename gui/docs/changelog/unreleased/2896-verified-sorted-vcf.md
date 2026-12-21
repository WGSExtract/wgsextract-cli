## Fixed

- After **Sort and index**, the Library recognizes `X_sorted.vcf.gz` as the usable copy of `X.vcf` instead of reporting that its copy names are taken. It checks that both files belong to the same person and are unchanged. This check covers files up to 3 MiB each ([#2896](https://github.com/WGSExtract/wgsextract-cli/issues/2896)).
