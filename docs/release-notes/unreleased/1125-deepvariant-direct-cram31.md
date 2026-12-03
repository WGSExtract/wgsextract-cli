## New

- `vcf deepvariant --direct-cram31` can skip the compatibility copy when testing
  a non-native DeepVariant build with a verified CRAM 3.1 decoder. Staging
  remains the default. Changing the mode reruns read-derived stages
  ([#1125, reducing pipeline intermediates](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
