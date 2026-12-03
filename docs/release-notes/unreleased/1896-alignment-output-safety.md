## Fixes

- Alignment writers refuse to overwrite input files through hard links or
  symlinks. `bam merge` replaces the completed alignment and its index together
  and removes obsolete indexes so readers cannot use stale coordinates
  ([#1896, alignment output safety](https://github.com/WGSExtract/wgsextract-cli/issues/1896)).
