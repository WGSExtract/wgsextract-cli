## Fixes

- Detailed hFASTA inspection now reports insertion contigs containing characters
  other than uppercase `ACGT` in `wgse-haploid-fasta/1` files. Plain and compressed
  inputs are checked without changing older phased hFASTA or dFASTA encoding
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).

## New

- Added a [haploid consensus FASTA guide](../../haploid-consensus-fasta.md) with
  generation and inspection examples, reference-coordinate and insertion
  encoding, and compatibility notes
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
