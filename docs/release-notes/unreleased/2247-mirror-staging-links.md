## Fixes

- Resource downloads now refuse a mirror staging folder or file that is a
  symbolic link or lies outside the server's allowed folders, both when a
  download is reviewed and before it starts, and never write to a staged mirror
  file that has another hard link, so resuming a mirrored download can no
  longer truncate a file elsewhere
  ([#2247, mirror staging paths](https://github.com/WGSExtract/wgsextract-cli/issues/2247)).
