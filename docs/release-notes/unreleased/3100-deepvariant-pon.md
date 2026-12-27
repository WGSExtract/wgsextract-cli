## Fixes

- Native DeepVariant now stops if it cannot query or read the panel of
  normals during somatic filtering. Previously a missing index could leave
  variants marked `PASS` ([#3100, panel lookup errors](https://github.com/WGSExtract/wgsextract-cli/issues/3100)).
