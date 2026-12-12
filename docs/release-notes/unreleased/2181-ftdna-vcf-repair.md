## Changed

- Use `wgsextract vcf repair --source ftdna` to fix legacy Family Tree DNA
  FILTER values in a VCF. It writes the same plain VCF as before, including
  when reading from stdin. Without `--source ftdna`, VCF repair still fixes
  compression, sorting, headers and indexes. Use `reads repair` to fix
  Family Tree DNA read names in a BAM or CRAM. WGS Extract migrates saved
  VCF repair jobs and results on first use after upgrading
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
