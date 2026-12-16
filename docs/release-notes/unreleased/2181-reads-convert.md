## Changed

- Use `wgsextract reads convert --to cram`, `--to bam`, `--to fastq`, or
  `--to ubam` to convert reads between CRAM, BAM, paired FASTQ, and
  queryname-sorted unaligned BAM (API operation `reads/convert`,
  `api.reads.convert`, `ReadsConvertParams`). Format-incompatible options are
  rejected, and inherited `config.toml` defaults that do not apply to the
  chosen format (such as `input_path` and `reference_fasta` for FASTQ-to-uBAM
  `--r1`) are ignored unless passed explicitly. WGS Extract migrates saved
  jobs, manifests, and reports on first use after upgrading
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
