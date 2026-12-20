## Fixes

- When inspecting BAM/CRAM alignments with `inspect` or `qc coverage` on the
  command line, `--ref` also takes a genome ID from `ref list`, such as
  `--ref hs37`, and uses that genome from the library `ref list` shows. It
  says when that genome isn't installed or indexed, or doesn't match the
  alignment, naming the matching genome when known, including masked against
  unmasked T2T CHM13 v2.0. An online-only FASTA of that genome still needs
  approval. A `--ref` value that is neither a file, a folder nor a genome ID
  is an error, even when earlier results are cached. The "reference is not
  installed" message now names the genome ID to pass as `--ref` when the
  alignment's sequence dictionary identifies it. Using installed references
  automatically without `--ref` is tracked in
  [#2886](https://github.com/WGSExtract/wgsextract-cli/issues/2886)
  ([#2859, inspect ignored --ref](https://github.com/WGSExtract/wgsextract-cli/issues/2859)).
