## Fixes

- Chromosome lookups now prefer the exact name when a file contains multiple
  aliases, such as both `MT` and `chrM`. Alignment sample checks no longer
  mistake a Windows line ending after an `SM` tag for part of the sample name.
