## New

- `ref index --aligner minimap2 --preset map-ont --ref hs38.fa.gz` saves an
  index that `reads align` and `reads realign` can reuse. Each long-read
  preset needs its own index. Reuse cuts startup time and memory for Oxford
  Nanopore and PacBio CLR reads. HiFi and sorting can still need more RAM
  ([#2976, alignment memory](https://github.com/WGSExtract/wgsextract-cli/issues/2976)).
