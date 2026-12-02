## Fixes

- `typing target-cnv` retains the GC-matched baseline depth and coverage bin
  for masked targets when a baseline is available. These targets still
  require a specialist caller and do not receive a copy-number call
  ([#1884, masked target-CNV depth](https://github.com/WGSExtract/wgsextract-cli/issues/1884)).
