## Fixes

- Preserve run names in numeric Trim Galore output names when **both `--r1`
  and `--r2` are supplied on the command line**, for `qc fastp` and
  `reads align` (including pet alignment). This is **part of
  [#3233, numeric Trim Galore names](https://github.com/WGSExtract/wgsextract-cli/issues/3233)**,
  not an automatic-pairing change.

  For `.fastq`, `.fq` and their `.gz` forms, both mate orders use the R1-derived
  stem below. The first filename stands for its matching `_2_val_2` mate too.

  | First filename | Previous stem (R1 first / R2 first) | Explicit CLI stem (either order) |
  | --- | --- | --- |
  | `run.R1.sample_1_val_1.fq.gz` | `run.sample_1_val_1` / `run.sample_2_val_2` | `run.R1.sample_val_1` |
  | `run.R2.sample_1_val_1.fastq` | `run.sample_1_val_1` / `run.sample_2_val_2` | `run.R2.sample_val_1` |
  | `run.R1.sample_1_001_val_1.fq` | `run.sample_1_001_val_1` / `run.sample_2_001_val_2` | `run.R1.sample_001_val_1` |
  | `sample_1_val_1.fastq.gz` | `sample_1_val` / `sample_2_val` | `sample_val_1` |

  Existing output files and journals are not renamed. A human alignment whose
  output name changes creates a new output and step journal rather than resuming
  the journal stored under the old name.

  Saved defaults retain their previous names except for the saved-pair
  `qc fastp --genome` and `reads align --genome` run-name fixes (including pet
  alignment) described in the companion #3233 notes.
  Inferred reads, one-mate overrides and direct API calls retain their previous
  output names. Scripted CLI invocations that pass both
  flags, including benchmark steps, use the new names too. Automatic
  selection, app grouping, filename warnings and alignment read-group fields
  are unchanged. Literal pairs such as `patient_1_val_1` / `patient_1_val_2`
  retain their existing names, as do explicit-mate Trim Galore names.

  Other compressed suffixes (`.bgz`, `.bgzf`, `.bz2`, `.ora`) retain their
  previous stems, even with both flags:

  | First filename | Retained stem (R1 first / R2 first) |
  | --- | --- |
  | `run.R1.sample_1_val_1.fastq.bgz` | `run.sample_1_val_1.fastq` / `run.sample_2_val_2.fastq` |
  | `run.R2.sample_1_001_val_1.fq.bgzf` | `run.sample_1_001_val_1.fq` / `run.sample_2_001_val_2.fq` |

  Numeric and explicit mate spellings can share a stem: `sample_1_val_1` /
  `sample_2_val_2` and `sample_R1_val_1` / `sample_R2_val_2` both produce
  `sample_val_1` with the two flags and a supported suffix. Use separate output
  folders if those spellings represent different input pairs. Retained compressed
  stems can also still collide across runs.
