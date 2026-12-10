## Fixes

- Y/MT extraction preflight reports alignment metadata as unavailable when a
  BAM's binary reference dictionary exceeds the header inspection budget, instead
  of attempting an unbounded read ([#2533](https://github.com/WGSExtract/wgsextract-cli/issues/2533)).
