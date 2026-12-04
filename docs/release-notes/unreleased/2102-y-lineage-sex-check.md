## Fixes

- Y-DNA haplogroup, Y-STR and private-Y-variant analysis now check sample sex
  before running. A female declaration or supported detection blocks Y-DNA
  analysis; use mtDNA instead, or pass `--force` if you have evidence of a Y
  chromosome. If the check is inconclusive, the command warns and continues.
