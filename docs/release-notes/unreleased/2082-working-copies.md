## New

- Selected coverage, bcftools calling and chunked realignment jobs can reuse
  verified SSD working copies of reads and references from slow storage. The
  cache keeps original paths in results and drops idle copies automatically.
  `auto` reuses existing copies; creating one requires `--working-copies always`
  ([#2082, SSD working copies](https://github.com/WGSExtract/wgsextract-cli/issues/2082)).
