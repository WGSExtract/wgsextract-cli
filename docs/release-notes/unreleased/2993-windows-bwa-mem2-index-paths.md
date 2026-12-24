## Fixes

- On Windows, BWA-MEM2 writes its index files next to the reference when the
  path is long, instead of in the working directory
  ([#2993, misplaced index files](https://github.com/WGSExtract/wgsextract-cli/issues/2993)).
  Paths of 260 characters or more need Windows long paths enabled. If you
  indexed a reference with a long path before, delete the files named only `.0123`,
  `.ann`, `.amb`, `.bwt.2bit.64` and `.pac` from the folder you ran the command
  in, then index the reference again.
