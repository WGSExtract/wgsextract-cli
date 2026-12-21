## Fixes

- After a Library `vcf sort --new-copy` job, `vcf index` preflight points to the sorted, indexed copy instead of suggesting another fix. Both files must be unchanged, belong to the same person and be at most 3 MiB each so the Library can verify their full contents ([#2896, sorted VCF copies](https://github.com/WGSExtract/wgsextract-cli/issues/2896)).
