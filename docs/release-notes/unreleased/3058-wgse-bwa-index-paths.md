## Fixes

- On Linux, `wgse-bwa` built from this release's source no longer crashes when a
  reference path is longer than about 1,000 characters. On macOS, where the
  system allows 1,023, it now reports a path that is too long instead of crashing
  ([#3058, long index paths](https://github.com/WGSExtract/wgsextract-cli/issues/3058)).
