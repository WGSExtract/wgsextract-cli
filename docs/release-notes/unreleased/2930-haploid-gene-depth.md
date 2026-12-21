## Changed

- `lookup gene` now halves the default `confidence_min_depth` callable threshold
  on haploid loci (non-PAR chrY, chrM, and male non-PAR chrX when sample sex is
  known), while honoring explicit `--min-depth` overrides verbatim
  ([#2930, haploid-aware gene callable depth](https://github.com/WGSExtract/wgsextract-cli/issues/2930)).
