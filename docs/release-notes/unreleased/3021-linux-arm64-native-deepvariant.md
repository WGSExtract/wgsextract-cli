## New

- On Linux ARM64, `call small --caller deepvariant` now runs the native
  `wgse-deepvariant` build without Docker when 0.4.2 or later is on `PATH` and
  `deepvariant_weights` is set. It calls the WGS model on the CPU. You build the
  package yourself for now, and WGS Extract never installs it. Otherwise the
  Docker image is used as before; `deepvariant_native = "off"` always uses it
  ([setup](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/deepvariant-arm64.md#native-build-without-docker),
  [#3021, native DeepVariant on Linux ARM64](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
