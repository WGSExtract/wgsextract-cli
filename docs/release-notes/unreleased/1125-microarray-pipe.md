## Changed

- Parallel microarray calling uses less scratch space by streaming calls into
  rsID annotation. The indexed VCF and exported kits are still kept
  ([#1125, streaming temporary files](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
