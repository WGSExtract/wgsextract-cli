## Fixes

- The fix in native **wgse-deepvariant 0.4.3**, which is awaiting publication, addresses a shutdown heap-corruption bug observed in the Linux x86-64 CUDA packages **0.4.0 and 0.4.2**. Those builds could abort after successful variant calling, including automatic CPU fallback. For direct CPU calls, use `--inference_backend=cpu` to avoid automatic fallback. Updating the CLI alone does not replace its currently pinned native 0.4.0 package ([#3166, CUDA shutdown abort](https://github.com/WGSExtract/wgsextract-cli/issues/3166)).
