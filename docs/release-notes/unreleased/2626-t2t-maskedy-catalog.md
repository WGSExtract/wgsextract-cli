## Changed

- `T2Tv20` in the reference genome catalog now points to the Y-PAR-masked
  T2T-CHM13 v2.0 analysis set (`chm13v2.0_maskedY.fa.gz`) as the first,
  recommended reference; the unmasked `chm13v2.0.fa.gz` is now listed under
  `T2Tv20u` in the advanced section
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).

## New

- Catalog reference genomes now record `Y PAR Masked` in `seed_genomes.csv`,
  exposed as `y_par_masked` in `ref library --list --json`, shown in the CLI
  listing details, and queryable via `is_y_par_masked()`
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).
