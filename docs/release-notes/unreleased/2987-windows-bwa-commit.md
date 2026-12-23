## Fixes

- On Windows, `reads align` and `reads realign` now check how much memory
  Windows can commit to BWA and sorting together. If CUDA would exceed a
  Windows job limit despite enough free RAM, BWA can use the CPU and keep
  the same alignment records ([#2987](https://github.com/WGSExtract/wgsextract-cli/issues/2987)).
