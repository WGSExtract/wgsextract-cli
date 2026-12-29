## Fixes

- For `.fastq`, `.fq` and their `.gz` forms, paired-read output names now keep
  run names such as `run.R1` and `run.R2` separate, and use the same stem for both
  Trim Galore mates, when the two filenames have opposite mate roles and the same
  library family and extension. Other suffixes retain their prior output-stem
  handling: for example, `run.R1.sample_1.fastq.bgz` still produces
  `run.sample_1.fastq` with its matching mate.
  Explicit pairs that do not match those observations keep their old R1-derived
  names: `s_R1_rep_1`/`s_R2_rep_1` still produces `s_rep_1`,
  `s_R1_rep_2`/`s_R2_rep_2` produces `s_rep_2`, and
  `s_R1.trimmed_val_1`/`s_R2.trimmed_val_2` produces `s.trimmed_val_1`. This affects
  `qc fastp` reads and reports, alignment and pet output filenames,
  and benchmark sample names. Ordinary Illumina,
  `_1`/`_2`, `.R1`/`.R2`, and R1-derived Trim Galore names are unchanged.
  The bare-number pair `1_001`/`2_001` still produces `_001`. BAM read-group
  ID, PU, SM and LB derivation is unchanged, including for single-end input;
  only output filenames change. Existing files are not renamed.
  Alternative mate spellings can now share an output stem: paired
  `run.R1.sample_1` and `run.R1.sample_R1` both produce `run.R1.sample`, just as
  plain `sample_1` and `sample_R1` already both produce `sample`.
  The changed stems in the regression tests are listed below for matching mate
  filenames with `.fastq`, `.fq`, `.fastq.gz` or `.fq.gz` extensions; the same
  rules apply to other sample/run names
  ([#3205, read naming](https://github.com/WGSExtract/wgsextract-cli/issues/3205)).

  | Input stem | Previous output stem | Corrected output stem |
  | --- | --- | --- |
  | `run.R1.sample_1` | `run.sample_1` | `run.R1.sample` |
  | `run.R1.sample_2` | `run.sample_2` | `run.R1.sample` |
  | `run.R2.sample_1` | `run.sample_1` | `run.R2.sample` |
  | `run.R2.sample_2` | `run.sample_2` | `run.R2.sample` |
  | `run_R1_sample_1` | `run_sample_1` | `run_R1_sample` |
  | `run_R1_sample_2` | `run_sample_2` | `run_R1_sample` |
  | `run_R2_sample_1` | `run_sample_1` | `run_R2_sample` |
  | `run_R2_sample_2` | `run_sample_2` | `run_R2_sample` |
  | `sample_R2_val_2` | `sample_val_2` | `sample_val_1` |
  | `s_R2_001_val_2` | `s_001_val_2` | `s_001_val_1` |
  | `s_S1_L001_R2_001_val_2` | `s_S1_L001_001_val_2` | `s_S1_L001_001_val_1` |
