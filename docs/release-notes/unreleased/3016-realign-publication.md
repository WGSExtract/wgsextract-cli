## Fixes

- If `reads realign` stops after writing a chunked BAM or CRAM, a rerun
  checks the file before reusing it, including files written by the previous
  release. If the inputs, tools or file changed, or verification fails, it
  keeps the file and shows its location. A forced restart with `--r1` now
  removes the old chunks only after the new run passes its checks
  ([#3016](https://github.com/WGSExtract/wgsextract-cli/issues/3016)).
