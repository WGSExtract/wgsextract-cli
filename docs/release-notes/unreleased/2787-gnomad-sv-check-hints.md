## Fixes

- `data check gnomad-sv` now exits with code `3` (`missing_dependency`,
  `public_data_missing`) when the selected table is not installed. Its error
  names the catalogue and build and gives a `data get` command with the selected
  source, build and reference-library folder, quoted for the host platform.
  An incomplete install, including an interrupted download with saved parts or
  a partial table, still exits with code `1`, now with the same recovery command
  ([#2787, Product UX and docs audit](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
