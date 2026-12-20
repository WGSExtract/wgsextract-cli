## Changed

- Working-copy inventory and removal responses now use schema-generated native
  models. Missing or wrongly typed fields and unknown extra fields are now
  rejected, including unknown fields in inventory rows. Existing timestamps,
  fractional policy values, row order and busy errors are unchanged
  ([#2839, native response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
