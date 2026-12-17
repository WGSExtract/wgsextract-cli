## Changed

- Consolidated coverage calculation and gVCF-to-VCF conversion under task-oriented
  command paths ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  No CLI or HTTP aliases are kept; saved jobs, manifests, step journals and
  reports on disk are migrated automatically on first use after upgrade.

  | Old CLI command | New CLI command | HTTP op | Python API |
  | --- | --- | --- | --- |
  | `info calculate-coverage` | `qc coverage` | `qc/coverage` | `api.qc.coverage(api.QcCoverageParams(...))` |
  | `info coverage-sample` | `qc coverage --quick` | `qc/coverage` (`quick=true`) | `api.qc.coverage(api.QcCoverageParams(..., quick=True))` |
  | `vcf gvcf-to-vcf` | `vcf convert --to vcf` | `vcf/convert` (`to="vcf"`) | `api.vcf.convert(api.VcfConvertParams(..., to="vcf"))` |
