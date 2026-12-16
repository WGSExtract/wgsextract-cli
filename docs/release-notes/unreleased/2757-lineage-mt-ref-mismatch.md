## Fixes

- `lineage mt` now refuses VCF inputs whose mitochondrial REF alleles match
  neither the rCRS nor CHM13v2.0's chrM, naming the first disagreeing
  position and expected vs observed bases instead of silently falling through
  ([#2757, mtDNA REF mismatch](https://github.com/WGSExtract/wgsextract-cli/issues/2757)).
