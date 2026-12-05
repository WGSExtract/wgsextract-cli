## Fixes

- `vcf bgzf --new-copy` can compress and index plain VCFs larger than 16 MiB
  and convert ordinary gzip VCFs to BGZF. Jobs estimate space for plain files
  and never replace the original or existing outputs.
