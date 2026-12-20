## Fixes

- `inspect` now finds a CRAM's reference genome installed with `ref get` when
  no `reference_library` is set, instead of saying it isn't installed.
  `--ref` also takes a genome ID from `ref list`, such as `--ref hs37d5`, and
  says when that genome doesn't match the alignment. A `--ref` value that is
  neither a file, a folder nor a genome ID is an error, even when earlier
  results are cached
  ([#2859, inspect ignored --ref](https://github.com/WGSExtract/wgsextract-cli/issues/2859)).
