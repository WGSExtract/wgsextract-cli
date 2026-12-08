## Fixes

- A download now keeps its `.partial` file open from hashing until it is
  published, and hashes it through that open file. Another file written at
  the `.partial` name after hashing could reuse the old file's inode number
  and pass the final check; it is now refused. If it slips in during the
  rename, it is moved back to the `.partial` name and the previous download
  and its `.download.json` record are restored
  ([#2424, commit keeps the hashed file open](https://github.com/WGSExtract/wgsextract-cli/issues/2424)).
