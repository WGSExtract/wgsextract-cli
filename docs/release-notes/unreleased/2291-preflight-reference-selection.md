## Fixes

- Preflight (`/estimate`, job admission and `deps ready`) now selects the
  reference FASTA by the run's own rules, so it checks the FASTA the run
  uses. An `MD5:` signature in the input header's `@CO` or `@RG` lines now
  selects the FASTA in preflight as it does in the run, and for `bam`,
  `reads sort`, `reads subset`, `reads unsort` and `extract` commands
  preflight no longer finds a FASTA beside the input, which those commands
  don't use. When the run's FASTA doesn't match the input, preflight reports
  `reference_mismatch`, `assembly_mismatch` or
  `reference_metadata_unavailable` for it rather than `reference_unconfirmed`.
  Without `--ref` or a configured `reference_library` it no longer searches
  the built-in default library, which the run doesn't use
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
- Preflight reports the reference as unconfirmed, rather than skipping to
  another FASTA, when it reaches an index over 8 MiB, a folder of more than
  256 files, an index or manifest that isn't a regular file, a folder it
  can't list, or a sample facts file it can't read within the allowed
  folders. A VCF whose header names no build also leaves a guessed FASTA
  unconfirmed, because the run reads the VCF's records for its build. Job
  admission then lists whole folders to find the FASTA; if it still can't,
  and a FASTA the job may use is online-only, it refuses the job
  (`409 reference_unconfirmed`) until online-only files are allowed
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
