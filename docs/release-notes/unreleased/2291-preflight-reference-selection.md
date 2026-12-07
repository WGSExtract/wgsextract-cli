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
  Without `--ref` or a configured `reference_library`, preflight searches the
  built-in default library only where the run does: `reads realign`, for the
  FASTA that decodes a CRAM input, and `vcf variantqc`
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
- Preflight reports the reference as unconfirmed, rather than skipping to
  another FASTA, when it reaches an index over 8 MiB, a folder of more than
  256 files, an index or manifest that isn't a regular file, a folder it
  can't list, or a sample facts file it can't read within the allowed
  folders. Job admission then names every online-only FASTA, or index of
  one, that the job may use, so the online-only consent dialog lists them
  before the job starts. Only when it can't list a folder, or a
  `manifest.json` beside the input is over 8 MiB or not a regular file, does
  it refuse the job (`409 reference_unconfirmed`) until online-only files
  are allowed; `/estimate` warns of this
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
- For a VCF whose header names no build, preflight checks the FASTA the run
  would guess and warns (`reference_unconfirmed`) that the run reads the
  VCF's records for its build and may use another FASTA. A guessed FASTA
  that doesn't fit the VCF's contigs is still an error, as before
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
- For a `reads realign` CRAM input, preflight takes `--ref` as the FASTA that
  decodes it only as the run does: its contigs match the CRAM's in name,
  length and order, and its `.dict` checksums match the CRAM's. When `--ref`
  has no `.dict`, preflight warns (`reference_unconfirmed`) that the run
  computes its checksums and may decode with a reference library FASTA
  instead, and job admission names both FASTAs' online-only files
  ([#2291](https://github.com/WGSExtract/wgsextract-cli/issues/2291)).
