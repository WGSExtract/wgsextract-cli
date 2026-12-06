## Changed

- Reorganised the ancestry, lineage and health CLI groups, Python API modules
  (`wgsextract_cli.api.ancestry`, `wgsextract_cli.api.health`,
  `wgsextract_cli.api.lineage`) and HTTP API operation paths (`/v1/ops/...`)
  around user tasks
  ([#2181, CLI and API reorganisation](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  Old command paths and HTTP operation names have been removed with no aliases
  or route redirects.

- **One-time on-disk migration:** existing result manifests
  (`wgsextract.result/1`), personal reports (`wgsextract.report/1`), saved
  server job records (`wgsextract.job/1`) and last-run records are migrated
  automatically once on first CLI or `wgsextract serve` startup after upgrade
  (tracked by a version marker in the state directory) so existing results stay
  readable without read-time fallbacks. Scripts can also run
  `wgsextract mygenomes migrate [PATH ...]` explicitly.

- **Command names changed (phase 1):**

  | Old command | New command |
  | --- | --- |
  | `qc ancestry` | `ancestry admixture` |
  | `qc relate` | `ancestry relate` |
  | `qc roh` | `ancestry roh` |
  | `lineage y-haplogroup` | `lineage y` |
  | `lineage mt-haplogroup` | `lineage mt` |
  | `vcf acmg` | `health acmg` |
  | `vcf pharmcat` | `health pgx` |
  | `vcf callability` | `health callability` |
  | `typing cyp2d6` | `health cyp2d6` |
  | `typing hla` | `health hla` |
  | `typing smn` | `health smn` |
  | `typing str` | `health repeats` |
  | `typing paraphase` | `health paralogs` |
  | `typing target-cnv` | `health target-cnv` |
  | `score pgs` | `health pgs` |
  | `panel bed` | `health panel bed` |
  | `panel check` | `health panel check` |
  | `panel audit` | `health panel audit` |
