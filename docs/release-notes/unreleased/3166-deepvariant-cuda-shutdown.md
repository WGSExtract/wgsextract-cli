## Fixes

- The native **wgse-deepvariant 0.4.3 package** fixes a shutdown heap-corruption bug observed in the Linux x86-64 CUDA packages **0.4.0 and 0.4.2**. Those builds could abort after successful variant calling, including automatic CPU fallback. Install the native 0.4.3 package to get the fix; updating the CLI alone does not replace its currently pinned native 0.4.0 package ([#3166, CUDA shutdown abort](https://github.com/WGSExtract/wgsextract-cli/issues/3166)).
