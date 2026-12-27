## Fixes

- `lineage y --engine clade-finder` now counts positive markers along the whole
  path from the root, not only at the clade itself. The old score favoured the
  ancestor with the most known SNPs: it placed HG002, a haplogroup J sample, at
  A0-T. Rerun results made with this engine in 0.18.0. A tie also names the
  deepest clade its candidates share
  ([#2165, Clade Finder engine](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
