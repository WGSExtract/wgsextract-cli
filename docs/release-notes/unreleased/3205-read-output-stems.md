## Fixes

- Paired-read output names now keep run names such as `run.R1` and `run.R2`
  separate, and use the same stem for both Trim Galore mates. This affects
  `qc fastp` reads and reports, alignment and pet output filenames,
  and benchmark sample names. Ordinary Illumina,
  `_1`/`_2`, `.R1`/`.R2`, and R1-derived Trim Galore names are unchanged.
  Existing files are not renamed. The changed stems in the regression tests
  are listed below; the same rules apply to other sample/run names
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
