## Changed

- With less than 10 GiB of available RAM or Windows commit headroom,
  `reads align` and `reads realign` use smaller batches for single-end
  ONT reads with a saved `map-ont` index and upstream minimap2. This
  reduced peak memory by about 1 GiB on a public HG002 sample.
