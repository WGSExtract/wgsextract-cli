## Fixes

- Inspection reads unindexed binary consensus FASTA files, and conversion accepts legacy offset-only FASTA slice headers.
- Consensus comparison falls back to chromosome rates when an optional recombination map is malformed or truncated.
- Custom annotation recognizes compressed resource suffixes consistently. Reference checks handle blank or malformed index rows, and VEP batch annotation ignores directories and tolerates malformed optional cache metadata.
