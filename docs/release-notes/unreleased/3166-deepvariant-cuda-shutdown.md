## Fixes

- Native DeepVariant 0.4.3 releases its ONNX Runtime environment before CUDA's process-exit handlers. This fixes a heap-corruption abort after successful variant calling, including automatic CPU fallback in affected CUDA builds ([#3166, CUDA shutdown abort](https://github.com/WGSExtract/wgsextract-cli/issues/3166)).
