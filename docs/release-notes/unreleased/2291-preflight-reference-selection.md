## Fixes

- Preflight (`/estimate`, job admission and `deps ready`) now selects the
  reference FASTA the run itself uses, so the two no longer disagree on the
  FASTA, its index or an online-only dependency. When the run's FASTA
  doesn't match the input, preflight reports `reference_mismatch`,
  `assembly_mismatch` or `reference_metadata_unavailable` for it rather than
  `reference_unconfirmed`. Without `--ref` or a configured
  `reference_library` it no longer searches the built-in default library,
  which the run doesn't use, and an index over 8 MiB or a folder of more
  than 256 files leaves the reference unconfirmed rather than skipped
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
