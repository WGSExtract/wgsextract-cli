## Fixes

- Saved workflow steps for ordinary reference status requests now discard the
  retired `--resource-build` and `--resource-release` options so they can be
  resumed after upgrade. Other options and their values are kept
  ([#2181, command migration](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Corrected `data check` help: checking gnomAD v4.1 without `--build` can create
  a missing index from local files, without downloading data.
