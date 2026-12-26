## Fixes

- Native DeepVariant now stops if an intermediate file loses records between
  steps. When copying a run, keep the hidden `.wgse-count` files with the
  data. Older files without counts still work, with a warning that missing
  records cannot be detected ([#3087, incomplete intermediate files](https://github.com/WGSExtract/wgsextract-cli/issues/3087)).
