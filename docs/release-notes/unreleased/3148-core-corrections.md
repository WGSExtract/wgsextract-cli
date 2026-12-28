## Fixes

- `inspect` counts one-base reads and keeps lab originals marked as such
  in older My Genomes folders. `library remove` now checks for unlisted files
  in hidden folders and among run records before deleting an entry.
- Realignment no longer treats a failed read-pairing check as an empty sample.
- `report-issue` redacts paths in suggested titles and no longer mistakes
  private folders named `wgsextract_cli` for source code.
- `lookup` checks the reference build and chromosome length before comparing
  consensus FASTA alleles. Calls found only in a gVCF use that file's caller
  and mapping quality definitions.
- Concurrent AADR exports to the same destination no longer mix files.
  Microarray liftover preserves quotation marks in CSV marker names.
- Personal reports omit phase sets for unphased ACMG calls and count unresolved
  Cyrius diplotypes as ambiguous, not resolved
  ([#3148, file handling and report corrections](https://github.com/WGSExtract/wgsextract-cli/issues/3148)).
