## Fixes

- Chromosome painting now checks the selected gVCF sample before reusing
  a consensus FASTA. `ancestry relate` leaves incompatible alleles unknown
  instead of counting them as matches to the reference.
- `consensus cfasta` now omits chrY from whole-genome output when the VCF
  records female sex in its reference evidence. Clair3 no longer treats
  ambiguous CRAM index entries as proof of zero coverage.
- `call phase` protects its input VCF from replacement, and `ancestry roh`
  keeps the previous marker table when no sites match. `call mt` and
  `dev fake-data` leave existing BAM and SAM files with temporary names alone.
- Overlapping exact coverage runs now write separate temporary files.
  Benchmarks started in the same second keep separate reports and logs.
- The `lookup variant` example now quotes the allele change so that pasting
  it into a shell does not redirect output to a file.
