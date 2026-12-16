## Fixes

- Reference build resolution in `lineage y`, `lineage y-str`, `lineage y-private`,
  `ancestry admixture`, `ancestry roh`, and `ReferenceLibrary.confirmed_build` now
  uses one shared `resolve_build` helper and centralized chrY length table
  (covering GRCh37/hg19, GRCh38/hg38, T2T-CHM13v2.0, and hg18). Y-only hg19
  inputs against an hg38-only library resolve to `hg19` rather than `hg38`,
  unrecognised-build inputs refuse with a `UsageError` instead of defaulting to
  `hg38`, and contradictory `--build` overrides are rejected
  ([#2755, build resolution and header checks](https://github.com/WGSExtract/wgsextract-cli/issues/2755)).
