## Fixes

- The library scan no longer reuses a folder listing or a file's cached header,
  fingerprint or VCF check when the file or folder changed within the
  filesystem's timestamp resolution of the previous scan. On whole-second
  filesystems such as ext3, HFS+ and many NFS or SMB shares, a file added or
  rewritten in the same second as a scan could stay hidden or out of date until
  it changed again. Only items changed that recently are read again on
  the next scan; the rest of the library is still reused
  ([#2787, Audit Product UX, docs and SOTA cluster 6](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
