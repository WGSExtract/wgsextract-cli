## Changed

- Use `wgsextract reads extract --region mt`, `--region y`, `--region ymt`,
  or `--region unmapped` to extract reads from a BAM or CRAM. Pass coordinates
  or a BED file to `--region`, or use `--gene`, for a custom selection. Use
  `--literal-region` for a contig or BED file with the same name as a preset.
  The preset output names are unchanged. `extract region` still writes BAM, VCF,
  or FASTA. WGS Extract migrates saved jobs and results on first use after
  upgrading ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
