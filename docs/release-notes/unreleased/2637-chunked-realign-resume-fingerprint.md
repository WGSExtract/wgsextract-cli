## Fixes

- Chunked long-read `reads realign` resume keys now record file identities
  (size, timestamps and content fingerprint) for local input, index, reference
  and CRAM-decode reference files without recalling online-only cloud files, so
  replacing an input or reference at the same path invalidates stale chunks
  instead of stitching them into the output
  ([#2637](https://github.com/WGSExtract/wgsextract-cli/issues/2637)).
