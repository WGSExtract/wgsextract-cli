## Fixes

- When BWA on Apple Silicon maps reads and marks duplicates in separate
  steps, setting the memory budget to `auto` now gives the same sort buffers
  as leaving it unset ([#2976](https://github.com/WGSExtract/wgsextract-cli/issues/2976)).
