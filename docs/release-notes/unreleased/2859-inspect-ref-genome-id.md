## Fixes

- Commands that read a CRAM or need a reference genome, such as `inspect`,
  `qc coverage`, `reads convert`, `call mt` and `microarray make`, now find a
  genome installed with `ref get` when no `reference_library` is set, instead
  of saying it isn't installed. The desktop app and server check the same
  library before starting the job, and an online-only FASTA there still needs
  approval.
  `--ref` also takes a genome ID from `ref list`, such as `--ref hs37d5`, in
  the library `ref list` shows. It says when that genome isn't installed or
  indexed, or doesn't match the alignment, including masked against unmasked
  T2T CHM13 v2.0. A `--ref` value that is neither a file, a folder nor a genome
  ID is an error, even when earlier results are cached
  ([#2859, inspect ignored --ref](https://github.com/WGSExtract/wgsextract-cli/issues/2859)).
