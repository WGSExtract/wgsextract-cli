## Fixes

- Commands that open library folders without following links work on Windows
  Server 2019 and Windows 10 version 1809. These versions refused every
  drive-letter path as if it were a link. Real links and junctions are still
  refused
  ([#3070](https://github.com/WGSExtract/wgsextract-cli/issues/3070)).
