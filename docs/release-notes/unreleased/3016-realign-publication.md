## Fixes

- If `reads realign` stops after writing a chunked BAM or CRAM, a rerun
  checks the file before reusing it. If the inputs, tools or file changed, or
  verification fails, it keeps the file and shows its location. Checkpoints
  from earlier development builds saved only the finished file's size, so a rerun
  leaves that file unchanged and asks you to restart with
  `--force-step align` or choose another `--outdir`. A forced restart with `--r1` now
  removes the old chunks only after the new run passes its checks
  ([#3016](https://github.com/WGSExtract/wgsextract-cli/issues/3016)).
