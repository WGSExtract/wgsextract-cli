## Fixes

- Keep earlier R1/R2 run names in `qc fastp --genome` outputs when both numeric
  Trim Galore mates are already saved and neither `--r1` nor `--r2` is supplied.
  For example, saved `run.R1.sample_1_val_1.fq` / `run.R1.sample_2_val_2.fq` now
  produce the stem `run.R1.sample_val_1`, instead of `run.sample_1_val_1`.
  The corresponding `run.R2` pair keeps `run.R2` too. Previously, processing
  both runs into the same folder replaced the first run's trimmed reads,
  reports and manifest. This also affected the default `WGSEv6/` destination
  when both runs' original reads were in one folder, and a shared configured
  output folder. Original reads are unchanged.

  This applies only to `.fastq`, `.fq` and their `.gz` forms where the old name
  dropped an earlier R1/R2 run token. Three-digit chunks are retained, and
  either saved mate order uses the R1-derived stem without reordering the reads.
  Ordinary saved pairs such as `sample_1_val_1` / `sample_2_val_2` still produce
  `sample_1_val`. Existing files are not renamed: affected reruns write a new
  set under the corrected name. Scripts expecting the old name need updating.

  Pairing, filename warnings, inferred choices, one-mate overrides, alignment
  and pet names, read-group fields, migration, and API/app runs are unchanged.
  Other compressed suffixes (`.bgz`, `.bgzf`, `.bz2`, `.ora`) retain their names.
  This is another part of #3233, not a complete automatic-pairing or app fix.

  Saved numeric pairs used by `reads align --genome`, including pet alignment,
  can still lose their run names. Different pairs targeting the same output
  folder can replace the earlier alignment and its index; pet runs can also
  replace the VCF and its index. Human alignment reruns when its input checks
  detect changed reads, rather than refusing the shared output name.
  For `.fastq`, `.fq` and their `.gz` forms, supply both `--r1` and `--r2` on the
  command line to keep these run names, or use a separate `--outdir` for each
  run. Use separate folders for the other compressed suffixes. Changing the
  output name or folder does not move existing results or reuse the human
  alignment's previous step journal.

  Alternative spellings can still share a stem: numeric
  `run.R1.sample_1_val_1` / `run.R1.sample_2_val_2` and explicit-mate
  `run.R1.sample_R1_val_1` / `run.R1.sample_R2_val_2` both produce
  `run.R1.sample_val_1`. Use a separate output folder for each run if these
  spellings represent different input pairs. Run labels such as `read1` and
  `read2` can also still be dropped, so use separate output folders for those
  runs to avoid overwriting one another. API/app runs and retained compressed
  names can still lose run tokens; use separate output folders for those too.
