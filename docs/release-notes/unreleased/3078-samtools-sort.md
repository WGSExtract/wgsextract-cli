## Removed

- Removed an unused Sambamba sorting option after samtools sorted the same
  BAM faster in every measured run. Alignment sorting already used samtools;
  supported BAM indexing and conversion still use Sambamba
  ([#3078, BAM sort benchmark](https://github.com/WGSExtract/wgsextract-cli/issues/3078)).
