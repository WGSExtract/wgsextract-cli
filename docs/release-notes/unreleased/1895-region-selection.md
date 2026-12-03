## Fixes

- Region selections now treat `chr20:1000000` as one base and keep
  thousands separators inside coordinates. Use `chr20:1000000-` to select
  through the end of the contig. Clair3 stages the same interval it calls,
  and grouped coordinates no longer turn into extra regions
  ([#1895, inconsistent region selection](https://github.com/WGSExtract/wgsextract-cli/issues/1895)).
