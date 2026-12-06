## Fixes

- Allow a small plain VCF to be copied and indexed beside its original with `vcf bgzf --new-copy`, without replacing an existing file.
- New VCF copies and genomic indexes use the source's read permissions, subject to umask.
