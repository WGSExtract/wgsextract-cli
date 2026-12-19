## Fixes

- Missing annotation data (including gnomAD SV tables during
  `annotate gnomad-sv`) and a missing cache for either VEP engine during
  `data check vep` now exit with code `3` (`missing_dependency`), with the
  structured codes `public_data_missing` and `vep_cache_missing`, respectively.
  The errors include the command to fetch the missing data; neither command
  downloads it automatically. An unreadable or damaged VEP cache and an
  installed gnomAD SV table whose contents changed since install remain
  failures with exit code `1`. Some other missing-data checks, including
  `data check gnomad-sv`, still exit with code `1`
  ([#2787, Product UX and docs audit](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
