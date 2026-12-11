## Changed

- Renamed 29 variant-calling, consensus, VCF and annotation commands around
  their tasks ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  Options and outputs are unchanged. HTTP and MCP use the new names only:
  replace spaces with `/` for HTTP and spaces and hyphens with `_` for MCP.
  Python operations are in `api.call`, `api.consensus`, `api.vcf` and
  `api.annotate`. Saved jobs and results are migrated on disk on first use
  after upgrade; update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `extract mito-fasta` | `consensus mt` |
  | `extract mito-vcf` | `call mt` |
  | `extract ydna-vcf` | `call y` |
  | `vcf call` | `call all` |
  | `vcf annotate` | `annotate custom` |
  | `vcf table` | `vcf export` |
  | `vcf prepare` | `vcf repair` |
  | `vcf clinvar` | `annotate clinvar` |
  | `vcf revel` | `annotate revel` |
  | `vcf gnomad` | `annotate gnomad` |
  | `vcf sv-freq` | `annotate gnomad-sv` |
  | `vcf pharmgkb` | `annotate pharmgkb` |
  | `vcf regulatory` | `annotate regulatory` |
  | `vcf gtex` | `annotate gtex` |
  | `vcf bgzf` | `vcf compress` |
  | `vep run` | `annotate vep` |
  | `vcf to-fasta` | `consensus apply` |
  | `vcf cnv` | `call cnv` |
  | `vcf sv` | `call sv` |
  | `vcf phase` | `call phase` |
  | `vcf impute` | `call impute` |
  | `vcf phylop` | `annotate phylop` |
  | `vcf cadd` | `annotate cadd` |
  | `vcf gerp` | `annotate gerp` |
  | `vcf spliceai` | `annotate spliceai` |
  | `vcf alphamissense` | `annotate alphamissense` |
  | `vcf chain-annotate` | `annotate chain` |
  | `raw to-fasta` | `consensus dfasta` |
  | `raw from-fasta` | `consensus to-gvcf` |

- HTTP job errors, preflight diagnostics and library readiness recommendations
  now suggest `vcf/compress` for VCF compression. The affected
  response schema fields are:
  - `wgsextract.server.responses/1:DetailedJobs.jobs[].error.repair.op`
  - `wgsextract.server.responses/1:DetailedJobs.jobs[].error.repair_op`
  - `wgsextract.server.responses/1:Diagnostic.repair.op`
  - `wgsextract.server.responses/1:Diagnostic.repair_op`
  - `wgsextract.server.responses/1:Estimate.diagnostics[].repair.op`
  - `wgsextract.server.responses/1:Estimate.diagnostics[].repair_op`
  - `wgsextract.server.responses/1:Job.error.repair.op`
  - `wgsextract.server.responses/1:Job.error.repair_op`
  - `wgsextract.server.responses/1:JobDetail.error.repair.op`
  - `wgsextract.server.responses/1:JobDetail.error.repair_op`
  - `wgsextract.server.responses/1:JobError.repair.op`
  - `wgsextract.server.responses/1:JobError.repair_op`
  - `wgsextract.server.responses/1:Library.people[].files[].readiness.repairs[].op`
  - `wgsextract.server.responses/1:Library.unassigned[].readiness.repairs[].op`
  - `wgsextract.server.responses/1:Library.unlisted[].readiness.repairs[].op`
  - `wgsextract.server.responses/1:LibraryFile.readiness.repairs[].op`
  - `wgsextract.server.responses/1:LibraryPerson.files[].readiness.repairs[].op`
  - `wgsextract.server.responses/1:LibraryReadiness.repairs[].op`
  - `wgsextract.server.responses/1:RepairHint.op`
  - `wgsextract.server.responses/1:RepairTarget.op`
