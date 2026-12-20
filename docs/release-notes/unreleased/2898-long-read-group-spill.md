## Fixes

- Chunked long-read `reads realign` now reserves enough scratch space for
  sorting its largest reference group; the estimate could be smaller than
  the sort's measured spill
  ([#2898, long-read assembly spill](https://github.com/WGSExtract/wgsextract-cli/issues/2898)).
