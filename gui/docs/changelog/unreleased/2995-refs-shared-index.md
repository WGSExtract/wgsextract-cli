## Fixed

- On ReFS drives, the Library no longer treats a lab file as generated, and so
  deletable, because it shares an older Windows file index with a generated
  file. For the same reason, app setup no longer skips updated app files, and
  the Library no longer rescans everything at each start
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
