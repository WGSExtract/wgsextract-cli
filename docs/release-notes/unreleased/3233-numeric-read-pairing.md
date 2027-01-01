## Fixes

- The library now recognises numeric Trim Galore mates such as
  `run.R1.sample_1_val_1.fq.gz` and `run.R1.sample_2_val_2.fq.gz` when choosing
  defaults. Runs and chunks stay separate. Duplicate or competing names prevent
  this match. Literal sample numbers and saved choices are unchanged. With
  `--genome` and no read overrides, `qc fastp` and `reads align` use the same
  output names for newly discovered pairs as for saved pairs.
