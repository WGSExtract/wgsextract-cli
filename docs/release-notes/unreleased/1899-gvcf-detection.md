## Fixes

- `vcf to-fasta` now masks uncovered gVCF bases even when the first reference
  block follows thousands of variants. VCF commands use the same gVCF
  detection rules, so `vcf trio` also recognizes parental reference blocks
  without a gVCF-specific header. `vcf trio` stops if merging those blocks
  would discard the span of a symbolic structural variant
  ([#1899, late gVCF reference blocks](https://github.com/WGSExtract/wgsextract-cli/issues/1899)).
