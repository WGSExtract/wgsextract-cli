## Fixes

- If `reads realign` stops after writing a chunked BAM or CRAM, a rerun
  checks the finished file before reusing it. If the tools or inputs changed,
  it keeps the file and explains how to resume or start over
  ([#3016](https://github.com/WGSExtract/wgsextract-cli/issues/3016)).
