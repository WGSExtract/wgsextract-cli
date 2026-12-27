## New

- `lineage mt --closest` also ranks published mitogenomes from a gVCF, an
  all-sites VCF, a cFASTA or an hFASTA on the rCRS, without `--contamination`.
  Positions the file doesn't call are left out, and a VCF with variants only is
  declined with the reason
  ([#2167, closest published mitogenomes](https://github.com/WGSExtract/wgsextract-cli/issues/2167)).
- `lineage mt` accepts haploid consensus FASTA (`.hfna`), such as
  `consensus hfasta --target mt` writes
  ([#2167, closest published mitogenomes](https://github.com/WGSExtract/wgsextract-cli/issues/2167)).
