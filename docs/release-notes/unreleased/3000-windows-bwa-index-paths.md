## Fixes

- The rebuilt Windows BWA and wgse-bwa packages no longer crash when a
  reference path is longer than 1,024 bytes
  ([#3000, long index paths](https://github.com/WGSExtract/wgsextract-cli/issues/3000)).
  Windows long paths must be enabled. The installed packages do not change
  until the new builds are released and pinned.
