## Added

- New UI Library quick fixes and preflight diagnostics now detect unsorted
  plain, gzip, or unindexed BGZF VCFs and offer a one-click "Sort and index"
  fix backed by `vcf/sort`, which writes a sorted, indexed copy beside the
  original and lists it when the job finishes
  ([#2176, VCF sort operation](https://github.com/WGSExtract/wgsextract-cli/issues/2176)).
