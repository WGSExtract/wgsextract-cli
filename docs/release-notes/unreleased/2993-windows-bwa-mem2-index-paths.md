## Fixes

- The rebuilt Windows BWA-MEM2 package writes its index files next to the
  reference when the path is long, instead of in the working directory
  ([#2993, misplaced index files](https://github.com/WGSExtract/wgsextract-cli/issues/2993)).
  The installed package does not change until the new build is released and
  pinned.
