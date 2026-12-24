## Fixes

- Native DeepVariant 0.1.0 through 0.4.1 could report success with an incomplete
  VCF after a record write failed, for example when a full disk gained space
  before the output was closed. Native 0.4.2 stops on that first error and
  checks the final VCF/BGZF close before reporting completion. The gVCF merge
  already checked record writes and final closes
  ([#3021, native DeepVariant qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
