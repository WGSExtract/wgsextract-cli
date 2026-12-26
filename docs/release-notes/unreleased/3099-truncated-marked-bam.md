## Fixes

- Aligning Ultima reads to CRAM with `rgatk`, or on Windows, now fails if the
  temporary duplicate-marked BAM is cut short. It could report success for a CRAM
  with reads missing
  ([#3099, incomplete CRAM](https://github.com/WGSExtract/wgsextract-cli/issues/3099)).
