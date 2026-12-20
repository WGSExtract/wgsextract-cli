## Fixes

- Library readiness no longer offers a fix that will refuse when a plain VCF's copy names are taken. If `X.vcf.gz` isn't a confirmed copy, it offers a sorted copy only when `X_sorted.vcf.gz` and its index names are free and the folder is writable; otherwise it explains why. A sorted copy beside the file counts as its usable copy when the earlier `vcf sort` job's recorded fingerprints still match both files, and `vcf index` preflight points to that copy ([#2888, fixes that can't run](https://github.com/WGSExtract/wgsextract-cli/issues/2888)).
