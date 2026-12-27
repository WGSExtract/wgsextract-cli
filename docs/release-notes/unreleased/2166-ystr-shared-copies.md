## Fixes

- `lineage y-str` no longer reports one value for both copies of DYS385, DYS459,
  YCAII, DYF395S1 or DYS413 when a few reads show a second value, or when there
  are too few reads to rule one out. Those copies are now `low_support`. Against
  lab typings of 562 men, wrong DYS385 values fell from 13 of 894 to 2 of 856
  ([#2166, Y-STR lab benchmark](https://github.com/WGSExtract/wgsextract-cli/issues/2166)).
