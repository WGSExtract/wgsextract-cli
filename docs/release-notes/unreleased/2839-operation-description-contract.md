## Changed

- Operation descriptions from `/v1/ops/{op}` now enforce the documented response
  schema. Missing required fields, null or wrongly typed values, unknown kind or
  certification values, and extra top-level fields are rejected. The `params`
  object remains open, and optional destructive flags still preserve explicit
  false values ([#2839, generated Go responses](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
