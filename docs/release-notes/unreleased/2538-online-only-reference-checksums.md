## Fixes

- The server now lists the exact online-only files it needs to resume a
  reference genome or gene map download, or to check the integrity of a
  reference resource with `ref status --verify-resource`. These checks can
  read the listed files after you approve them
  ([#2538](https://github.com/WGSExtract/wgsextract-cli/issues/2538)).
