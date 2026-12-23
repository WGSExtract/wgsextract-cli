## Fixes

- A downloaded file that is changed twice in quick succession is always checked
  again. Before, the second check could reuse the first one's result, so a
  damaged file could pass or a restored one could be reported as damaged. On
  drives whose file times are too coarse or unknown, such as FAT and network
  drives, every check now reads the whole file
  ([#1901](https://github.com/WGSExtract/wgsextract-cli/issues/1901)).
