## Changed

- A long-read realignment that was interrupted now stops, and keeps its finished
  chunks, when the input, reference, tools or settings have changed. It used to
  start over. Restore them to continue, or use `--force-step align` to start the
  alignment again ([#3012](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
- On Apple silicon, a new alignment that would run out of disk space in stages
  on the GPU uses the CPU instead when that fits. An alignment already under way
  keeps its plan ([#3012](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
