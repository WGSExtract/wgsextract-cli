## Fixes

- On Windows, `vcf sort` works in folders with long paths, 260 characters or
  more included, when Windows long paths are enabled ([#2990, sorting under
  long paths](https://github.com/WGSExtract/wgsextract-cli/issues/2990)). It
  works with the Windows tools that are already installed. Long network folders
  still need a shorter path.
