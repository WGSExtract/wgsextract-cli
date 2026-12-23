## Changed

- The `wgse-clair3` 0.1.1 source build for Apple Silicon reuses repeated
  calculations when `call small --caller clair3 --gpu` writes a gVCF. The
  pinned Apple GPU package is still 0.1.0. The CPU and default NVIDIA builds
  already include this optimization in Clair3 2.0.6
  ([#3002, Apple GPU gVCF speed](https://github.com/WGSExtract/wgsextract-cli/issues/3002)).
