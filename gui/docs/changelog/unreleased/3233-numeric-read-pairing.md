## Fixed

- The library groups numeric Trim Galore mates such as `sample_1_val_1.fq.gz`
  and `sample_2_val_2.fq.gz` when the match is unambiguous. It keeps different
  runs and chunks separate and respects sample numbers in literal pairs such as
  `patient_1_val_1.fq.gz` and `patient_1_val_2.fq.gz`.

  Add both mates together for the same person to save the pair as the default
  when no reads are already selected. If you add R1 separately first, adding
  R2 later keeps the saved single-end choice.
