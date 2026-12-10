## Fixes

- YFull Y/MT extraction and its readiness check now use the same source
  reference selection, including signatures stored in alignment headers.
  Readiness checks block when they cannot confirm a reference within their
  inspection limits; direct CLI extraction still searches the full library
  and reads large indexes. Pass a specific FASTA with readable indexes to
  bypass a large library search in readiness checks ([#2270](https://github.com/WGSExtract/wgsextract-cli/issues/2270)).
