## Changed

- With the optional compact bwa-mem3 build installed, `reads align` and
  `reads realign` can now map first, then mark duplicates and sort. They do
  this when running the steps together needs more memory than is free. For a
  30× genome the estimate falls from about 17–20 GiB to 12 GiB. The records
  are the same, but the run needs more temporary disk space
  ([#3056, compact bwa-mem3](https://github.com/WGSExtract/wgsextract-cli/issues/3056)).
