## Changed

- A long-read realignment that was interrupted now stops, and keeps its finished
  chunks, when the input, reference, tools or settings have changed. It used to
  start over. Restore them to continue, or use `--force-step align` to start the
  alignment again ([#3012](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
- On Apple silicon, a new short-read alignment uses the CPU when the GPU method
  needs more disk space than you have, if the CPU method fits in memory and on
  disk. An alignment already under way keeps its plan ([#3012](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
