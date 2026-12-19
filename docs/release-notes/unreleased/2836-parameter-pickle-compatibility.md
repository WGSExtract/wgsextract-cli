## Fixes

- Python API parameter objects saved with pickle before the task-module split
  remain loadable for extraction, Clair3 ONNX, variant calling, annotation and
  consensus commands ([#2836, task-owned command modules](https://github.com/WGSExtract/wgsextract-cli/issues/2836)).
