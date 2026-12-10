## Fixes

- BAM indexing and conversion now retry once with samtools if sambamba crashes,
  as `reads sort` already does. This keeps targeted Y calls from failing when
  sambamba crashes while indexing the temporary BAM. The retry logs the crash
  signal and does not run after a cancellation or an ordinary tool failure
  ([#2565, sambamba crash fallback](https://github.com/WGSExtract/wgsextract-cli/issues/2565)).
