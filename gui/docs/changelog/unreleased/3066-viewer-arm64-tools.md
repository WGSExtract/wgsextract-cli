## Fixed

- On Windows ARM64, the genome viewer no longer runs x64 builds of `samtools`,
  `bcftools` or `tabix` when it chooses where to open a file. With an older
  WGS Extract CLI, which can't check them, it asks you to update the CLI
  ([#3066, tool launches that skipped the check](https://github.com/WGSExtract/wgsextract-cli/issues/3066)).
