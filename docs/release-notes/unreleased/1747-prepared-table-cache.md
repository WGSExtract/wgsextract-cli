## Fixes

- Plain annotation tables reuse their compressed working copies when the input
  is unchanged, even if the original and the copy have the same timestamp.
  Changes in file size or identity invalidate the copy even if the input's
  timestamp is preserved ([#1747, prepared-table cache](https://github.com/WGSExtract/wgsextract-cli/issues/1747)).
