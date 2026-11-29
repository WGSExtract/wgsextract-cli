## Changed

- Reference recompression and annotation table builders now use the CPU thread
  count set by `--threads` or `cpu_threads` in `config.toml`. The compressed
  files and their indexes remain compatible.
