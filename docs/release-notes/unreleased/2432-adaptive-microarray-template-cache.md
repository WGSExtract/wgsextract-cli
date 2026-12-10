## Changed

- `microarray merge` and `microarray compare` now enable the in-memory chip
  template cache only when available memory (and any configured `memory_limit`
  in `config.toml`) comfortably exceeds twice the estimated cache size plus
  1 GiB of headroom, and stream templates otherwise with identical output
  ([#2432, adaptive microarray template cache](https://github.com/WGSExtract/wgsextract-cli/issues/2432)).
