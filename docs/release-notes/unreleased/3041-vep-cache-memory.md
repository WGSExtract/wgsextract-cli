## Changed

- With less than 12 GiB of memory available, `data get vep` builds the
  default human GRCh38 cache in stages to reduce peak memory use. It
  keeps known variants and can take longer.
