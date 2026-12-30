## Changed

- The optional Apple Silicon `clair3-mps` environment now pins `wgse-clair3`
  0.2.0 build 1, based on Clair3 2.0.6. Its bounded gVCF likelihood cache
  avoids repeated calculations; cache-on and cache-off qualification produced
  identical VCF and gVCF records. This also includes upstream's allele-count
  fix: reads clipped at a deletion breakpoint no longer count as reference
  support, so some DP, AD and AF values differ from the previous 2.0.5 package.
  Install explicitly with `pixi install --locked -e clair3-mps`; calling never
  installs it automatically. CPU, CUDA and ONNX environments and the existing
  gVCF time estimate are unchanged
  ([#3002, Clair3 Apple GPU gVCF cache](https://github.com/WGSExtract/wgsextract-cli/issues/3002)).
