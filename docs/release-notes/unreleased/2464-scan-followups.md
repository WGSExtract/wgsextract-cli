## Fixes

- `mygenomes scan` and `mygenomes add` now find an explicitly named file even
  when it was first found under a folder alias. The Library server retains quick
  plans for import by ID, so a large quick plan no longer needs to be sent back.
  Both quick and deep imports by ID check file identity, including for FASTQ,
  and reject plans from an older library version. Retained plans expire after
  30 minutes.
