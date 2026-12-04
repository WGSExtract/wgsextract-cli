## New

- Selected coverage, bcftools calling and chunked realignment jobs can reuse
  verified SSD working copies of reads and references from slow storage. The
  cache keeps original paths in results and drops idle copies automatically.
  `auto` can create a copy for full-input multi-pass or concurrent regional
  reads from slow storage; sampled and single-pass reads stay on the original
  ([#2082, SSD working copies](https://github.com/WGSExtract/wgsextract-cli/issues/2082)).
