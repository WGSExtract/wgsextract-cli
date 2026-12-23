## Fixes

- A downloaded file that is changed twice within a few milliseconds is always
  checked again. Before, the second check could reuse the first one's result,
  so a restored file could be reported as damaged
  ([#1901](https://github.com/WGSExtract/wgsextract-cli/issues/1901)).
