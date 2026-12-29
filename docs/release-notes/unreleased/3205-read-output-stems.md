## Fixes

- For recognised FASTQ suffixes, paired-read output names now keep
  run names such as `run.R1` and `run.R2` separate when the two filenames have
  opposite mate roles and the same
  library family and extension. This includes `.fastq` and `.fq`, their `.gz`,
  `.bgz`, `.bgzf` and `.bz2` forms, and `.fastq.ora`. For `.fastq`, `.fq` and their
  `.gz` forms, both Trim Galore mates now use the same output stem too. Other
  output stems retain their prior suffix handling:
  for example, paired `sample_R1.fastq.bgz` still produces `sample.fastq`, and
  single-end `sample_1.fastq.bgz` still produces `sample_1.fastq`.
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
  Alternative mate spellings can now share an output stem within each suffix:
  matching `run.R1.sample_1` and `run.R1.sample_R1` pairs both produce
  `run.R1.sample` with `.fastq`, `.fq` or their `.gz` forms, and
  `run.R1.sample.fastq` with `.fastq.bgz`, for example. Plain `sample_1` and
  `sample_R1` already both produce `sample` with `.fastq`, `.fq` or their `.gz`
  forms.
  The changed stems in the regression tests are listed below for matching mate
  filenames with `.fastq`, `.fq`, `.fastq.gz` or `.fq.gz` extensions; the same
  mate corrections apply to other sample/run names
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

  For the additional compressed suffixes, the corrected names retain the
  leftover `.fastq` or `.fq`, keeping `.fastq` and `.fq` names separate from
  each other and from `.gz` outputs. These examples have matching `_2` mates;
  exchanging the mates gives the same corrected stem, and `run.R2` stays
  separate from `run.R1`. Trim Galore names with these additional suffixes keep their old
  stems, including any leftover suffix: `sample_R1_val_1.fastq.bgz` still gives
  `sample_val_1.fastq`, and `sample_R2_val_2.fastq.bgz` gives `sample_val_2.fastq`.

  | Input filename | Previous output stem | Corrected output stem |
  | --- | --- | --- |
  | `run.R1.sample_1.fastq.bgz` | `run.sample_1.fastq` | `run.R1.sample.fastq` |
  | `run.R1.sample_1.fq.bgz` | `run.sample_1.fq` | `run.R1.sample.fq` |
  | `run.R1.sample_1.fastq.bgzf` | `run.sample_1.fastq` | `run.R1.sample.fastq` |
  | `run.R1.sample_1.fq.bgzf` | `run.sample_1.fq` | `run.R1.sample.fq` |
  | `run.R1.sample_1.fastq.bz2` | `run.sample_1.fastq` | `run.R1.sample.fastq` |
  | `run.R1.sample_1.fq.bz2` | `run.sample_1.fq` | `run.R1.sample.fq` |
  | `run.R1.sample_1.fastq.ora` | `run.sample_1.fastq` | `run.R1.sample.fastq` |
