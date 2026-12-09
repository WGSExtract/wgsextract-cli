## Fixes

- YFull Y/MT extraction and its readiness check now use the same source
  reference selection, including signatures stored in alignment headers.
  Both stop if the reference metadata is too large to inspect or the library
  is too large to search. Pass a specific FASTA with readable indexes to
  bypass a large library search ([#2270](https://github.com/WGSExtract/wgsextract-cli/issues/2270)).
