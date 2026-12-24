## Fixes

- Native DeepVariant gVCF postprocessing writes resolved contigs to disk instead
  of keeping the whole genome's called variants in memory, reducing memory use
  on 16 GB machines ([#3021, Linux ARM64 qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
