## Changed

- Reorganised the `ancestry`, `lineage`, `health` and `reads` CLI groups,
  Python API modules (`wgsextract_cli.api.ancestry`, `wgsextract_cli.api.health`,
  `wgsextract_cli.api.lineage`, `wgsextract_cli.api.reads`) and HTTP API
  operation paths (`/v1/ops/...`) around user tasks
  ([#2181, CLI and API reorganisation](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  Old command paths and HTTP operation names have been removed with no aliases
  or route redirects.

- **One-time on-disk migration:** existing result manifests
  (`wgsextract.result/1`), personal reports (`wgsextract.report/1`), saved
  server job records (`wgsextract.job/1`), last-run records and matching
  SHA-256 bindings in `wgsextract.cohort/1` manifests under the configured
  library (`mygenomes_library`), `output_directory`, workspace,
  `server_allowed_paths`, server `--allow` folders and state directory are
  migrated automatically once per root on first CLI or `wgsextract serve`
  startup after upgrade (skipped for read-only `wgsextract serve --mcp`
  sessions without `--allow-jobs`). Results stored outside those locations
  (such as `WGSEv6/` folders beside inputs when `output_directory` is unset)
  need `wgsextract mygenomes migrate PATH`. Direct `wgsextract_cli.api` Python
  calls do not trigger automatic migration; run `wgsextract mygenomes migrate`
  (or `api.mygenomes.migrate`) first before reading pre-upgrade manifests from
  Python.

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

- **Command names changed (phase 2: `reads`):**

  | Old command | New command |
  | --- | --- |
  | `align` | `reads align` |
  | `realign` | `reads realign` |
  | `basecall` | `reads basecall` |
  | `bam sort` | `reads sort` |
  | `bam unsort` | `reads unsort` |
  | `bam index` | `reads index` |
  | `bam unindex` | `reads unindex` |
  | `bam merge` | `reads merge` |
  | `fastq split` | `reads split` |
  | `extract bam-subset` | `reads subset` |
  | `repair ftdna-bam` | `reads repair` |
  | `fastq archive` | `reads archive` |
  | `fastq restore` | `reads restore` |
