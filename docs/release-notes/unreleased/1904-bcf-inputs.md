## Fixes

- Variant annotation accepts BCF input with or without a reference FASTA
  and preserves original allele depths when splitting multiallelic calls.
  Commands that need an indexed VCF now convert BCF instead of compressing
  the binary data again ([#1904, BCF input failures](https://github.com/WGSExtract/wgsextract-cli/issues/1904)).
