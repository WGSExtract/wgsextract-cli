## Fixes

- `reads align --genome` now retains earlier `R1`/`R2` run labels in saved human
  and pet read pairs such as `run.R1.sample_1_val_1.fq` and
  `run.R1.sample_2_val_2.fq`. This keeps results from those runs separate
  ([#3233, saved read-pair output names](https://github.com/WGSExtract/wgsextract-cli/issues/3233)).

  This applies only to `.fastq`, `.fq` and their `.gz` forms when the old name
  dropped an earlier R1/R2 run token and neither `--r1`, `--r2` nor `--input`
  overrides the saved selection. Other compressed suffixes retain their
  previous names; use separate output folders if those names would collide.

  Existing files and journals are not renamed. Affected reruns write new
  outputs under the corrected name. Human alignments create a new step journal
  rather than resuming the journal stored under the old name. Other output
  names, read selection and grouping, read-group fields, and app/API naming are
  unchanged.
