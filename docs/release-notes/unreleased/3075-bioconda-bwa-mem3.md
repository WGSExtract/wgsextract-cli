## Changed

- The optional Bioconda `bwa-mem3` environment now uses 0.19.0 on Linux and
  macOS. It still cannot stand in for BWA-MEM2 because it lacks the
  reference-start fix ([#3075, tool pin updates](https://github.com/WGSExtract/wgsextract-cli/issues/3075)).
