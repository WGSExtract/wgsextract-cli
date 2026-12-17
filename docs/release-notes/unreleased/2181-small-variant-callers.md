## Changed

- Use `wgsextract call small --caller` to select `bcftools`, `freebayes`,
  `gatk`, `deepvariant`, or `clair3`. The default remains bcftools SNP
  calling; use `--variants indel` for the separate bcftools indel VCF. The
  other callers still write their own indexed VCFs of SNPs and indels.
  The experimental `call clair3-onnx` tensor diagnostic is unchanged. WGS
  Extract migrates saved jobs and results on first use after upgrading
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
