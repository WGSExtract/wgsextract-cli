## New

- Experimental Clair3 inference on native Windows x64 and Linux x64 with
  ONNX Runtime CPU. `ref clair3-onnx` exports the pinned SUP v400 checkpoints
  locally on Linux; `vcf clair3-onnx` scores precomputed tensors. No weights
  are distributed, and the Windows command does not run BAM-to-VCF
  ([#1120, Windows CPU inference](https://github.com/WGSExtract/wgsextract-cli/issues/1120)).
