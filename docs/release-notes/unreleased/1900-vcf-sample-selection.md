## Fixes

- `info gene`, `vcf table`, and other single-person VCF commands no longer
  assume the first sample. Choose a column with `--sample` or configure an
  exact sample name for the workspace. Cohort commands still read all samples
  ([#1900, multi-sample VCF selection](https://github.com/WGSExtract/wgsextract-cli/issues/1900)).
