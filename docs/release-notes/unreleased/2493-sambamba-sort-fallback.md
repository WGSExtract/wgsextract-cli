## Fixes

- `reads sort` now retries once with samtools if sambamba dies from a crash
  signal (including an unexpected `SIGKILL`). It does not retry a cancellation
  or a failed input stream. The retry writes and indexes a fresh
  coordinate-sorted BAM and records the sorter and signal in the result warning
  ([#2493, sambamba sort crash](https://github.com/WGSExtract/wgsextract-cli/issues/2493)).
