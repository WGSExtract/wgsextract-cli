## Fixes

- Library person pages keep results from single-sample jobs when `--sample`
  only names the output, such as a BAM merge. Selecting a sample from the
  input still prevents inferred ownership.
