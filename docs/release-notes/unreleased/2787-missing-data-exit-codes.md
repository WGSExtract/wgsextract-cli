## Fixes

- Missing data for `annotate clinvar`, `annotate revel`, `annotate cadd`,
  `annotate gerp`, `annotate phylop`, `annotate gnomad`, `annotate spliceai`,
  `annotate alphamissense` and `annotate pharmgkb`, missing gnomAD SV tables
  during `annotate gnomad-sv`, and a missing cache for either VEP engine during
  `data check vep` now exit with code `3` (`missing_dependency`), with the
  structured codes `public_data_missing` and `vep_cache_missing`, respectively.
  The errors include the command to fetch the missing data; neither command
  downloads it automatically. An unreadable or damaged VEP cache and an
  installed gnomAD SV table that changed or became unreadable since install,
  including a malformed or unreadable install receipt, remain failures with
  exit code `1`. The gnomAD SV recovery commands preserve the reference-library
  destination with `--ref`. Some other missing-data checks, including
  missing tracks during `annotate regulatory` or `annotate gtex` and missing
  tables during `data check gnomad-sv`, still exit with code `1`
  ([#2787, Product UX and docs audit](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
