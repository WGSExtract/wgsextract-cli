## Fixes

- A missing gnomAD SV table during `annotate gnomad-sv` and a missing vep-rs
  cache during `data check vep` now exit with code `3` (`missing_dependency`),
  with the structured codes `public_data_missing` and `vep_cache_missing`,
  respectively. Both errors still include the command to fetch the missing
  data; neither command downloads it automatically. An unreadable or damaged
  cache remains a failure with exit code `1`
  ([#2787, Product UX and docs audit](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
