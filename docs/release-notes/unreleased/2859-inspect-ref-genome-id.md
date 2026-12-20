## Fixes

- When inspecting BAM/CRAM alignments, `inspect` and `qc coverage` now find
  the alignment's reference genome installed with `ref get` when no
  `reference_library` is set and neither `--ref` nor `reference_fasta` gives
  one, instead of saying it isn't installed. They use a genome from that
  library only when its sequences match the alignment's header. The desktop
  app and server check the same library before starting the job, and an
  online-only FASTA there still needs approval. For these two commands,
  `--ref` also takes a genome ID from `ref list`, such as `--ref hs37d5`, in
  the library `ref list` shows. It says when that genome isn't installed or
  indexed, or doesn't match the alignment, naming the matching genome when
  known, including masked against unmasked T2T CHM13 v2.0. A `--ref` value
  that is neither a file, a folder nor a genome ID is an error, even when
  earlier results are cached
  ([#2859, inspect ignored --ref](https://github.com/WGSExtract/wgsextract-cli/issues/2859)).
