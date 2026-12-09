## Fixes

- `reads sort` now logs a warning and retries once with samtools if sambamba
  is killed by a signal. The retry writes and indexes a fresh coordinate-sorted
  BAM ([#2493, sambamba sort crash](https://github.com/WGSExtract/wgsextract-cli/issues/2493)).
