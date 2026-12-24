## Fixes

- Native DeepVariant 0.4.2 stops when make_examples cannot write or close a
  small-model call or gVCF reference shard. Previously these errors were
  ignored, so a full disk could silently remove calls or reference blocks
  even though make_examples reported success
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).
