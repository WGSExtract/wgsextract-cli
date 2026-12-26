## Changed

- With less than 13 GiB of available RAM or Windows commit headroom,
  `reads align` and `reads realign` now also free minimap2's per-thread
  buffers after very long ONT reads. This applies to single-end reads with a
  saved `map-ont` index and upstream minimap2. On the 3,000 longest reads of
  a public HG002 sample, peak memory fell by about 0.7 GiB at four threads
  and the alignments were identical
  ([#3040, minimap2 mapping memory](https://github.com/WGSExtract/wgsextract-cli/issues/3040)).
