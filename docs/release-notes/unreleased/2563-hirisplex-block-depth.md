## Fixes

- `extract hirisplex-s` reports filtered gVCF reference blocks and blocks
  without a required minimum depth as missing/unusable, not low coverage.
  Both still produce `NA` in the CSV ([#2563, gVCF block depth](https://github.com/WGSExtract/wgsextract-cli/issues/2563)).
