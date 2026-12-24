## Fixes

- On Windows ARM64, every analysis tool is now checked before it starts. Some
  checks and queries, such as the `samtools` conversion checks, could still run
  an x64 build
  ([#3066, tool launches that skipped the check](https://github.com/WGSExtract/wgsextract-cli/issues/3066)).
