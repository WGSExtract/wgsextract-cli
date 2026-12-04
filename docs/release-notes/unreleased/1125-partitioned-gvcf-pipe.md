## Changed

- Partitioned variant and gVCF calling uses less scratch space by streaming
  clipped partitions through sorting without writing an unsorted combined
  VCF ([#1125, streaming temporary files](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
- bcftools variant calling also avoids an extra scratch VCF when gathering
  parallel SNP calls or writing single-part reference evidence.
