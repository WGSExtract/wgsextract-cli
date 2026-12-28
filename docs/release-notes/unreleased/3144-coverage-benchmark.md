## Fixes

- The microarray coverage benchmark now detects changes to input files
  before reusing earlier scores, even when file sizes stay the same.
- The benchmark keeps the sample identifier in the local resume record
  and leaves it out of `summary.json`.
