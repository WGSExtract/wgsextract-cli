## Fixes

- The CLI uses UTF-8 for its text files and tool output, so non-ASCII text no
  longer depends on the system's default encoding
  ([#1926, explicit text encoding](https://github.com/WGSExtract/wgsextract-cli/issues/1926)).
