## Fixed

- Bound a Library folder scan to the library version from before the scan
  started: if the library changes while the scan runs, the proposals now say
  so and can't be added until you refresh the library, instead of adding files
  against ownership the scan read from an older library (#2251).
