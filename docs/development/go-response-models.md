# Native response model generation

`scripts/gen_go_responses.py` reads
`src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json`.
The schema is produced from Python's transport records by
`scripts/gen_server_contracts.py`. Run `pixi run python scripts/regen.py` to
regenerate in dependency order, or add `--check` to check the tracked contracts
without writing. Generation uses only Python's standard
library, not a Go schema tool or runtime validator.

`tests/test_go_response_models.py` checks freshness, repeat generation, stale
output detection and schema drift. The Go response contract tests in
`daemon/internal/server/response_schema_contract_test.go` compare struct JSON
fields with schema properties, including generated envelopes, to catch Go-only
fields even for open definitions. Full and minimal JSON fixtures also validate
against the schema: unknown fields are rejected only where
`additionalProperties: false` explicitly closes the definition; omitted
`additionalProperties` permits them. Generated files include a digest of their
selected definitions so constraint-only changes also require regeneration.
Every definition must be classified as generated, a non-response, or pending.

## Generated inventory

`daemon/internal/jobs/responses_generated.go` owns these schema definitions (Go
names match unless shown):

- `OnlineOnlyDisclosure`, `WorkingCopyUsage`, `JobProgress`, `RepairHint`
- `WorkingCopyView`, `WorkingCopies`, `WorkingCopyRemoved`, `DiskEstimate`
- `JobError`, `FailureAdvice`, `JobInvocation`, `JobOrigin`, `JobQueue`, `JobInputs`
- `ReferenceDownload`, `JobEvent`, `JobSummary`, `JobDetail`, `JobHistoryUsage`
- `Job` → `JobView`, `OperationSummary`, `OperationDescription`, `Capabilities`
- `CoverageChromosome`, `CoverageSummary`, `LibrarySex` → `SexEvidence`
- `LibraryScanFile`, `LibraryScanProposal`, `LibraryScanLimited`,
  `LibraryScanResult`, `LibraryScanProgress`, `LibraryImportItem`
- `VariantPage`
- `Estimate`, `Diagnostic`, `PublicDownloadTarget`, `DownloadRerun`, `OfflineRerun`
- `CoverageBandRow`, `CoverageBands`, `CoverageOutcome`, with separate
  `CoverageOutcomeSummary`, `CoverageOutcomeChromosome` and
  `CoverageOutcomeSexEvidence` types for the interactive bridge. These use the
  same schema definitions as the receipt types but keep the bridge's former
  alphabetical key order and include explicitly empty optional strings.

`daemon/internal/server/responses_generated.go` owns `Health`, used directly by
`/v1/health`, and `Index`, used by the CLI-only `/v1` and `/v1/` routes. `Index`
keeps the previous map's alphabetical key order and emits `[]` for unconfigured
allowed paths. `Error` and `ErrorDetail` are used by the standard `/v1` bridge
error writer and the library folder diagnostic writer. Their key order and
omitted optional fields match the former map writers. HTTP contract tests
compare these response bodies byte for byte with the former map encoding.
The same file also owns the `Operations` listing envelope, which references
existing generated `jobs.OperationSummary` values. The envelope preserves the
previous map's JSON bytes, including null versus empty operation lists. Existing
job handlers use the generated job types without adapters.
Methods remain in their original source files. `Kind` and `Status` stay
hand-written because they have domain constants and lifecycle methods. The
private ordering fields in `JobSummary` and `JobDetail` are generator-owned Go
metadata, not public schema properties.

Go representation choices in the generator preserve the previous field names,
integer widths, pointer semantics and `omitempty` tags. Optional numeric values
and selected optional booleans retain explicit zero/false through pointers;
optional strings and flags follow the omission rules of each writer. Schema
string literals use Go strings (or existing named types). Strict bridge decoders
check allowed values separately. `RepairHint.params` retains `map[string]any` for string/boolean values
because Go has no union scalar.

`daemon/internal/library/responses_generated.go` owns `BrowseEntry`,
`LibraryBrowse`, `LibraryDisk` and `LibraryDisks`, used directly by the browse and
disk handlers. `GenomeSelection` and `DiskReservation` remain hand-written internal
records, not HTTP responses. The same generated file owns the mutation responses
`LibraryMutationResult` → Go `LibraryRevision`, `LibraryPersonCreated`, `LibraryPersonRemoved`,
`LibraryRegistration` and `LibraryFileMoved`. Mutation request structs remain
hand-written. `LibraryAvatar` is generated too; its timestamp remains `int64`,
its entity-tag field remains `ETag`, and its `Clone` method stays in `photo.go`.
`LibraryRemovableFile` and `LibraryRemovableOutputs` are generated and used by
the removable-output listing handler. Their required slice fields retain null
versus empty-array serialization. `DeleteOutputsRequest` remains a request;
`DeleteOutputsResult` is not present in the checked-in response schema.

Mutation receipts retain a required `version`. When `refresh_required` is true,
it is the stale pre-commit inventory token, not a freshly scanned version.
Clients refresh rather than replaying the committed mutation. Request records
continue to use `LibraryRevision` in the schema; the response-only
`LibraryMutationResult` supplies the generated Go `LibraryRevision` type.

Library `CoverageChromosome`, `CoverageSummary` and `LibrarySex` are generated
separately from their jobs-package counterparts. Existing clone methods stay in
`types.go`. The generator's package-specific field-order metadata preserves the
library coverage JSON byte order, while fields and requiredness still come from
the schema. Optional numeric values and coverage booleans remain pointers;
required chromosomes retain null versus empty-array serialization.

`LibrarySelection` is generated too; all three selection strings remain required,
including empty values. The `LibraryPerson` and `Library` inventory envelopes are
also generated. Their clone and redaction methods stay in `types.go`. Required
slices preserve null versus empty arrays, and the person envelope retains its
existing avatar-before-sex-evidence byte order through package-specific metadata.
`LibraryFile` and `LibraryReadiness` are generated too, with native-only file
metadata and the open repair-hint representation described below.
`RepairTarget` is generated in the library package for `makeRepairHint`, which
constructs the three required repair fields. Its alphabetical field order keeps
the former map writer's JSON bytes, including empty paths, false parameters and
null versus empty parameter maps. The factory does not set consent fields.
`LibraryReadiness.Repairs` remains `[]any`: decoding open hints still preserves
unknown fields rather than narrowing them to this factory's generated record.

Server `LibrarySuggestion` and `LibrarySuggestionEvidence` are generated too.
The existing comparison validation and cancellation APIs remain unchanged; the
HTTP handler converts their validated reports to the generated response types.
Alphabetical field ordering preserves the old map-backed JSON bytes, including
nested evidence. Integer-valued fields retain the validator's `float64`
representation rather than narrowing large numbers or changing negative zero.
Required nullable reasons remain pointers and required matches retain arrays.
Raw-byte snapshots compare the previous map writer and the generated writer.

## Exclusions

- `RepairTarget`, `RepairHint` and `OnlineOnlyDisclosure` remain open schema
  definitions. Generating their known fields does not close their schemas.
- Desktop string errors, MCP errors, and native errors with extra payload
  fields (such as library `reason` and `path`) do not use the standard `Error`
  model. They keep their existing writers.
- Request definitions included in the shared schema are not response models:
  `LibraryPersonCreate`, `LibraryPersonUpdate`, `LibraryConfirmation`,
  `LibraryPersonRemove`, `LibraryVisibility`, `LibraryBatchVisibility`,
  `LibraryPrimaryUpdate`, `LibraryFileOriginUpdate`, `LibraryOriginUpdate`,
  `LibraryFileMove`, `LibraryScanRequest`, `LibraryImportRequest` and
  `LibraryImportDecision`.
- `LibraryRegistrationIds` is a schema base for `LibraryRegistration`, not a
  separate reply. `LibraryRegistration` already contains both ID fields.
- `jobs.JobRecord` is the durable on-disk job format, not a response schema
  definition. It deliberately remains hand-written, including its nullable
  timestamps, ordering metadata and non-serialized sidecar fields. Its nested
  response values now use generated types. The response schema has `Job`,
  `JobDetail` and `JobSummary`, not `JobRecord`; no persistence fields are added
  to those HTTP definitions. Any separate job-record schema correction must
  preserve that distinction.
- Internal worker protocol, receipts, caches, preflight requests and operation
  specifications are not HTTP response DTOs and are not generated here.

Server `Jobs` and `DetailedJobs` own the native `/v1/jobs` list envelopes, using
existing generated `jobs.JobSummary` and `jobs.JobDetail` values. Required lists
retain null versus empty arrays, and the ETag writer remains unchanged. Source
candidate lists and Next's local completion/remote projections remain separate
wire shapes, not replacements for these schema envelopes.

Server `JobHistoryRemoved` owns both native job-history removal replies (batch
POST and single-job DELETE). Its required removed-ID list preserves null, empty
arrays and ID order. History storage and removal semantics are unchanged.

Library `LibraryAvatarUpdate` and `LibraryAvatarRemoval` own the native photo
upload/delete reply envelopes. Both retain avatar pointers; a successful upload
returns an avatar, while deletion may return null or a fallback photo. The update
pointer also preserves the former map's null serialization. Deletion fields are
alphabetically ordered, matching the old map, while nested avatars keep their
existing struct order. Photo storage and discovery are unchanged.

### Other wire formats

Manifest and report lookups return the loaded
document (`jobs.LookupDocument`); neither has a response definition. Source-filtered and Next job lists use distinct
projections (including Next's `complete` key), outside `Jobs`/`DetailedJobs`.

### Operation descriptions

`jobs.OperationDescription` is generated and used directly by the native
`/v1/ops/{op}` handler. Owner-approved Q49 tightens the preflight decoder to the
closed schema: all six required fields must be present, strings and optional
booleans cannot be null, and kind and certification must match their enums.
Unknown envelope fields are rejected. `params` remains an open JSON object,
including arbitrary nested parameter-schema values. Optional booleans use
pointers so explicit false is preserved; absent flags stay absent. Alphabetical
fields preserve the old map writer's bytes.

The producer audit covers Python `Operation.describe`/`describe_http` and the
plan-helper forwarding path; Go only forwards the validated description. All
eight producer fields are in the schema. Current and shipped guided desktop
readers (v0.15.0, v0.16.0, v0.17.0 and v0.17.2) consume `op`, `params` and the
optional `destructive_allowed` flag. The separate Tools path fetches descriptions
through `gui/next/src/tools/api.ts:describe`; `tools/Preflight.svelte` reads
`command` and `certification` (with `op` and parameter-schema fallbacks), and
`tools/destructive-confirm.ts:needsDestructiveConfirmation` reads `destructive`
and `params`. `batch/review-analyses.ts:reviewAnalyses` uses the same fetcher and
reads `op`, `params` and `kind`. All these fields are retained; no reader requires
an extra envelope field. Closing the envelope removes formerly accepted
empty/incomplete objects, null or wrongly typed fields, unknown enum values and
extra properties, not any shipped producer output. Browser description fixtures
now include the required fields.

### Capabilities audit and compatibility decision (#2839, Q49)

The old `PythonPreflightEvaluator.Capabilities` accepted every non-null JSON
object. Beyond the four required nullable fields in the schema, that included:

- Missing any or all of `architecture`, `gpu`, `logical_cpus`, `memory_bytes`.
- Any non-string, non-null architecture/GPU value: numbers, booleans, arrays,
  objects. Any non-integer, non-null CPU/memory value: strings, booleans, arrays,
  objects and fractional numbers.
- Arbitrary unknown keys and values. These were actually schema-valid because
  the previous definition did not forbid additional properties.

The real producer, `server/preflight.py:capabilities`, always emits exactly the
four required fields, using strings, integers or null. `plan_helper.py` forwards
that dictionary without adding fields. Native `/v1/system` forwards and caches
the result without adding fields. The real contract test checks this exact key
set against a running server.

Next's `tools/api.ts:system` requests the generated `Capabilities` interface;
`Preflight.svelte` uses the four documented fields and `CompatibilityStrip.svelte`
uses architecture/GPU. No Next runtime code uses unknown keys or wrong field
types. No GUI app or CLI runtime capabilities consumer was found. Partial and
legacy-shaped browser fixtures (including `cpus`/`memory_gb`) were test mocks,
not shipped producers; they now return schema-valid values. The separate
`dev-mock/shared/shells/v2/api-proposed.js` contract deliberately models a proposed
system API; `scripts/preview-tools.mjs` translates it to the four public fields,
so the proposed contract stays separate.

**Decision:** reject missing required fields and wrong types. With the owner's
explicit approval, close `Capabilities` with `additionalProperties: false` and
reject unused unknown keys too. This closes a previously schema-valid shape and
is documented in the capabilities release fragment. Nullable and negative
integer values remain accepted; no positivity constraint is added.

`jobs.Capabilities` is generated and used directly by the query interface,
preflight cache and native server cache/writer. Fields are alphabetical to match
map-backed JSON. Nullable integers retain `*float64` because the former decoder
used float64, preserving large-number and negative-zero JSON bytes. Validation
checks exact integrality before accepting those numbers; it does not round a
fraction into an integer. Cache cloning preserves independent pointer values.
Raw-byte snapshots compare maps and generated structs with the same literal
JSON for nulls, zero/empty strings, populated values, large numbers and negative
zero. Negative regressions cover each missing field, wrong types and extras;
a real preflight bridge regression proves invalid replies are not cached.


### LibraryFile audit and compatibility decision (#2839, Q49)

`daemon/internal/library/responses_generated.go` owns `LibraryFile`. Unlike the
preflight bridge families, file inventory is a native scanner response, not an
unvalidated worker object. Exact validation stays in contract tests; there is no
runtime validation or serialization adapter in the scan hot path.

The native scanner constructs the five required fields and enriches only the
schema's optional fields in scanner.go, mygenomes.go, lineage/coverage enrichment
and mutations. OnlineOnly, RefSignature, CompanionIDs and withholdRemote remain
private Go metadata, not JSON properties. Python's
library_mygenomes.load_mygenomes_catalog produces LibraryFile TypedDict values;
library.py adds build/depth/sex/coverage evidence and library_lineage.py adds source
and result IDs. Every public field is already in the schema. Contract tests
validate real native GET /v1/library responses and Python catalog output against
the closed definition, plus a full optional-field fixture and invalid shapes.

Current and shipped Next readers (v0.15.0, v0.16.0, v0.17.0, v0.17.2) in library.ts
accept kind/size_bytes and project them to local tag/size_gb display values. The
local being_made status and path/tag/size_gb properties belong to Next's completion
and display projections, not LibraryFile. FileRow uses file identity, status,
size and build/ref display fields; sample-sex.ts uses sex_evidence and
y_sex_evidence. jobs/subjects.ts uses active_job, person_sources_complete, job
and source_ids. The sex_pending/sex_refreshing consumer is App.svelte's
applyLibrarySnapshot, which schedules another library read while sex work is
pending; it is not FileRow, sample-sex or jobs/subjects. The same pending-flag
reader exists in all four audited releases. The separate
Tools path consumes GenomeFile through library.ts and library-source-picker,
context.ts and multi-sources.ts: location, build/ref, kind (projected to tag),
selection and readiness are retained. App library-list.ts renders its separate
RowSpec/control contract, not LibraryFile. No audited shipped reader needs an
extra native file property. Complete historical readers and inventories are in
the issue's local file-audit evidence.

**Decision:** close LibraryFile with additionalProperties: false under the
owner-approved Q49 direction. Unknown properties were formerly schema-valid and
are now rejected by contract validation, not by a new runtime gate. Required
presence, enums and types are unchanged. The native field order, named FileKind,
FileStatus and Origin types, int64 size and existing omitempty semantics remain
unchanged. Raw-byte snapshots compare the former struct and generated writer,
including negative zero, wide size values, escaping and internal-field omission.
The five previously schema-only fields are optional pointers with omitempty:
y_sex_evidence, sex_pending, sex_refreshing, person_sources_complete and active_job.
Nil leaves existing scanner output unchanged; explicit false remains available
for future producer values. Clone retains independent pointer values.


### LibraryReadiness audit and compatibility decision (#2839, Q49)

`daemon/internal/library/responses_generated.go` owns `LibraryReadiness`. Like
LibraryFile, it is a native producer validated at test time, not an object-only
preflight bridge. scanner.go emits index state/blockers, variant checks, quick
repair flags, coordinate sorting and repair hints; vcf_readiness.go supplies
possible source names. Python library_catalog.catalog_readiness emits only
catalog_reference and reference_download_bytes, with the documented enum and an
integer size. The native scanner does not currently set these latter two fields;
new optional pointers omit nil and retain explicit zero. Both real producers are
validated against the closed schema in contract tests. Real native GET fixtures
validate all seven repair-factory branches against RepairHint: reads/sort,
reads/index, vcf/index, and both new_copy modes of vcf/sort and vcf/compress.
Each fixture asserts the operation, path, input and copy mode before schema
validation. File-scoped allowed roots with a My Genomes scan root exercise the
non-copy sort branch; directory-scoped access instead allows a sorted copy.

The generator retains native field order and omitempty, including the existing
PossibleSources Go name. Its explicit Repairs []any representation override is
necessary because RepairHint remains open: schema-valid nested extra properties
must not disappear through a typed closed record. That override asserts the
schema still references RepairHint and fails generation if the shape changes.
RepairHint closure is outside this family. Native repair-factory bytes, nested
extras/nulls, false params and empty-list omission are checked against the former
readiness writer in raw-byte snapshots.

Current and shipped Next library.ts readers (v0.15.0, v0.16.0, v0.17.0, v0.17.2)
retain the readiness envelope. The independent consumer groups are:

| Reader | Consumed readiness fields |
| --- | --- |
| routes/library/FileRow.svelte | index (refresh key); display/repair decisions delegate to model.ts and repair-plan.ts |
| routes/library/FixReview.svelte and repair-plan.ts | index, coordinate_sorted, variant_problem, variant_check_pending, fastq_uncompressed, index_blocker, quick_sort, quick_compress, possible_source_names, repairs (op/path/params) |
| routes/library/model.ts | catalog_reference, fastq_uncompressed, possible_source_names, variant_problem, index, coordinate_sorted, index_blocker, quick_compress |
| batch/analyses.ts | variant_problem, index (eligibility/ranking), catalog_reference (source ranking/reference diagnostics) |
| tasks/multi-person.ts | index (alignment ranking and relationship eligibility) |
| tools/gene/GenePage.svelte | index (viewer-track selection) |
| tools/multi-sources.ts and context.ts | index, coordinate_sorted (source eligibility) |
| guided/Ancestry.svelte | index, coordinate_sorted, quick_compress (guided repair choices) |
| routes/library/person-sex-detect.ts | index, index_blocker, coordinate_sorted, catalog_reference, plain_vcf, quick_compress, quick_sort, variant_problem (source choices) |
| AddIndex.svelte and AddGenome.svelte | index (stale/missing repair and import help) |
| App.svelte | index (local missing-index review projection) |

Batch and library-model consumers exist in all four audited releases. Historical
model.ts also reads variant_check_pending and coordinate_sorted to track checks.
The gene viewer's index reader exists in all four releases; multi-person's index
reader exists in v0.17.0 and v0.17.2 (the module is absent in v0.15.0/v0.16.0).
The older v0.15.0/v0.16.0 repair readers use the retired name for VCF compression; v0.17.0/v0.17.2 and current
readers use vcf/compress. That operation rename predates this model migration;
neither file/readiness change renames emitted operations or adds a compatibility
adapter. All consumed fields are retained, and no audited shipped reader requires
an unknown readiness property. Complete historical sources and field inventories
are in the local readiness audit. Tools ReferenceReadiness, recipe-modes and
ToolForm use separate preflight/reference state, not this readiness envelope;
CSS readiness classes in matrix components are not wire-field consumers.

**Decision:** close LibraryReadiness alone under owner-approved Q49. Previously
schema-valid unknown envelope properties now fail development-time validation;
there is no new runtime validation gate or JSON adapter. Requiredness, enums,
nullable behavior (optional non-null values), nested RepairHint openness and
native producer output remain unchanged. This does not complete #2839.


### Coverage outcome and bands audit (#2839, Q49)

`jobs.CoverageOutcome`, `CoverageBands` and `CoverageBandRow` are generated and
used directly by `JobWorkflowEvaluator`, its concurrency limiter and the native
and Next coverage GET writers. This is an interactive Python preflight response,
not native per-file enrichment: exact validation runs at the bridge. No runtime
validation was added to native library scanning or receipt enrichment.

Python `coverage_results.coverage_outcome` builds the required summary and optional
bands/bands_unavailable. `parse_bands_bytes` emits n_gaps_excluded and rows, each
with name and fractions. `plan_helper_coverage.handle_job_coverage` independently
builds the same outcome using verified receipts and pinned band parsing, then
plan_helper forwards it. No producer adds another property to these three
objects. Summary/chromosome/sex producers are audited in the core-family section below.

Current and shipped desktop readers v0.15.0, v0.16.0, v0.17.0 and v0.17.2 were
retrieved with `git show TAG:path`. `jobs/api.ts:coverage` fetches the outcome;
`jobs/JobResult.svelte` hosts `coverage/JobCoverage.svelte`. That component reads
summary, bands and bands_unavailable, with band n_gaps_excluded, rows, row name
and fractions. Summary presentation delegates to CoverageFacts and ChromosomeDepth,
which read depth, mapped percentage, read properties and chromosome fields,
not summary.sex_evidence. JobCoverage does not read sex evidence either. All four
releases use these same outcome and band fields. Optional sex evidence remains
preserved and recursively validated, but no audited coverage presentation reader
consumes it. The v0.17.0/v0.17.2 coverage models declare that optional field;
the v0.15.0/v0.16.0 models do not. A model declaration is not runtime consumption.
The independent Tools path is
`tools/JobReceipt.svelte` → JobCoverage → jobs/api.ts:coverage; it exists in all
four releases and uses the same response, not an artifact-reader projection.
Tools gene coverage is a different gene report, not CoverageOutcome. Library
coverage readers consume CoverageSummary, not this outcome envelope. The older
app job-server proxy forwards authenticated response bodies without interpreting
coverage fields; its complete v0.15.0/v0.16.0 sources were inspected (that proxy
is absent in v0.17.0/v0.17.2). No current app runtime outcome reader was found.
Complete reader captures and field inventories are in the local coverage audit.

**Decision:** the outcome/bands delivery closed CoverageOutcome, CoverageBands and
CoverageBandRow under owner-approved Q49. The core-family delivery below closes
its three nested definitions too. The bridge validates all six recursively.
Optional known values cannot be null. No fraction bounds, row-count constraint or
positivity rule was added beyond the checked-in schema.

Alphabetical fields preserve the former map writer's bytes. Optional
bands_unavailable uses a pointer to retain explicit false; absent flags stay
absent. Required band arrays preserve direct-writer null versus empty bytes,
while the bridge requires non-null arrays. Complete full/minimal generated
fixtures, negative schema/parser tests, real Python producer validation and
native/Next GET schema checks cover the contract. Routing browser mocks return
schema-valid outcomes and assert that coverage routes serve the requested job.
This completes this family, not all of #2839.

### Coverage core and sex audit (#2839, Q49)

The native jobs and library CoverageSummary, CoverageChromosome and
LibrarySex (jobs.SexEvidence) structs remain unchanged. Receipt extraction,
indexed library coverage/sex lookups, scanner enrichment and person aggregation
are recurring per-file hot paths. They receive development-time contract tests,
not runtime schema validation or JSON adapters. The interactive Python
JobCoverage bridge validates exact nested shapes before returning the outcome.

Python coverage_results.coverage_receipt builds the four required summary fields
and only the nine optional schema fields; _chromosomes normalizes name/depth/
breadth_pct, and _sex_evidence and sex_receipt normalize the four sex fields.
plan_helper_coverage uses the same receipt builder; cached summaries originate
there, rather than arbitrary persisted response maps. library._add_facts,
apply_observed_sex and summarize_person_sex explicitly construct those four sex
fields. apply_coverage_enrichment attaches normalized coverage summaries.
Native jobs/coverage.go extracts the same summary/chromosome fields; jobs/sex.go
normalizes observed evidence from whole-file coverage and verified
library/facts/detect-sex receipts. Detection evidence can use a microarray-derived
method; standalone microarray/identify receipts are not promoted to library sex
evidence (jobs/sex.go:401–407, sex_test.go:201–226 and
server/library_sex_test.go:276–282).
server/library_coverage.go converts these types without adding properties.
library/mygenomes.go:factToSexEvidence constructs catalog evidence,
people.go:SummarizePersonSex constructs person evidence, and types.go clones and
redacts the same fields. No producer adds an unknown property. Normalization,
sex interpretation, remote redaction and existing eligibility rules are unchanged.

Current and shipped readers v0.15.0, v0.16.0, v0.17.0 and v0.17.2 were inspected
using full git-show source captures and per-tag inventories. Independent readers:

| Reader | Core fields consumed |
| --- | --- |
| coverage/JobCoverage.svelte | scope, region, sampled, depth_method, breadth_method, n_gaps_excluded directly; facts/chromosome display delegates to the components below |
| coverage/CoverageFacts.svelte | mean_depth, depth_method, mapped_pct, read_length, paired |
| coverage/ChromosomeDepth.svelte and model.ts | chromosomes (name/depth/breadth_pct), depth_method, breadth_method, mean_depth, scope |
| routes/library/PersonCoverage.svelte | job_id (result link), sampled, chromosomes; separate file/person sex evidence for value/confidence/declared |
| routes/library/file-detail.ts:matchFileJobs | coverage.job_id for lineage-linked job matching (v0.17.0/v0.17.2 and current; module absent in earlier tags) |
| routes/library/FileRow.svelte and model.ts | mean_depth, depth_method, mapped_pct |
| routes/library/person-summary.ts | mean_depth for ranking and display |
| routes/library/PersonSex.svelte | observed_sex value/method/confidence/declared and declared sex_evidence |
| sample-sex.ts and its library, guided, batch and Tools callers | person/file/y_sex_evidence value/method/confidence/declared |
| jobs/JobRelatedness.svelte | person/file sex_evidence.declared and .value directly, using relatednessSex rather than sample-sex helpers |
| tools/source-properties.ts | observed/file/person sex-evidence value (v0.17.0/v0.17.2 and current; absent in earlier tags) |

library.ts preserves nested coverage and sex evidence while projecting native
file metadata to desktop display values. The presentation readers above are in
all four releases except the noted file-detail and Tools source-properties
additions. The separate Tools receipt path hosts JobCoverage and its
CoverageFacts/ChromosomeDepth components in all four releases; Tools source
selection additionally uses the
sample-sex helpers and, in later releases, source-properties. JobCoverage and its
facts/chromosome presentation do not read summary.sex_evidence; later model
declarations are not runtime consumption. Gene coverage and detection-job result
metrics are separate contracts. No app runtime core-model reader or shipped
reader requiring unknown core properties was found.

**Decision:** close CoverageSummary, CoverageChromosome and LibrarySex with
additionalProperties: false under owner-approved Q49 after this audit. Unknown
properties were formerly schema-valid; they now fail development-time validation
and the interactive bridge. Requiredness, enums, numeric constraints and native
producer bytes are unchanged. Duplicate nested keys are rejected by the bridge;
its established top-level last-summary-wins behavior is retained.

`CoverageOutcome.Summary` uses a generated view of the closed core definitions.
It preserves the former map bytes: nested keys are alphabetical and an
explicitly empty `region` is not omitted. Native receipt structs keep their
original field order and omission rules. Both views come from the same
definitions. The existing bridge validation and its last-wins behavior for
duplicate outer fields are unchanged. Outcome snapshots compare with the
former map encoder, including explicit zero/false/empty values, negative zero,
wide numbers and escaping.
Complete native jobs/library full/minimal fixtures and real enriched library GET
responses validate the closed core definitions. Real Python receipt, chromosome,
sex, enrichment and aggregation producers validate too. No native hot-path gate
was added. This is a partial delivery of #2839.


### Working-copy inventory and removal audit (#2839, Q49)

`jobs.WorkingCopyView`, `jobs.WorkingCopies` and `jobs.WorkingCopyRemoved` are
schema-generated and used directly by the preflight query interface, concurrency
limiter, and both native `/v1/working-copies` and `/api/next/working-copies`
handlers. These settings queries are not the recurring job-progress path.
`WorkingCopyUsage` remains its separate, open job-response definition.

Python `server/working_copies.py:inventory` emits all four inventory properties
and all five properties in each row, filtering allowed sources, deduplicating IDs
and sorting by last-used time. `remove` emits only `removed: true` on success;
not-found and busy errors remain unchanged. `plan_helper.py` forwards both
results without additions. Native handlers forward the same values without
adding fields. The previous bridge accepted any non-null object, including
missing fields, wrong types and arbitrary extras.

Current Next `settings/WorkingCopies.svelte` reads the inventory through
`working-copies.ts:copyInventory`: `idle_hours`, `copies`, and row
`id/source/bytes/last_used/in_use`. It projects source basenames to display names.
Removal uses HTTP status and the busy error code, not an extra success property.
`settings/api.ts` and Storage settings handle a separate configuration contract.
Complete sources retrieved with `git show TAG:path` for v0.15.0, v0.16.0,
v0.17.0 and v0.17.2 confirm the same inventory and removal readers. Their source
captures and per-release inventories are in `out/2839/working-copy-readers/`.
No current or audited shipped app reader interprets the working-copy inventory
response. The v0.15.0/v0.16.0 app `web/src/server/routes/job-server.ts` proxy
forwards the authenticated inventory/removal status and body without reading
inventory fields; its complete source was audited too. That proxy is absent in
v0.17.0/v0.17.2 (native handlers own those routes). The independent Tools-path audit (`tools/api.ts` plus all current and
shipped Next/app source inventories) found no inventory/removal reader: Tools
preflight estimates and JobResult use separate working-copy policy/usage values.
No audited consumer depends on unknown inventory, row or removal properties.
The settings browser mock now emits the complete inventory envelope; its rows
and removal reply were already complete. Native query mocks now include both
policy numbers. No required-presence assertion was weakened.

**Decision:** under the owner-approved Q49 direction, close these three
complete definitions with `additionalProperties: false`. The bridge now rejects
missing, null, wrongly typed and extra properties, including extra row fields.
`mode` remains an unrestricted string because the schema has no enum. Negative
numbers, fractional timestamps/hours and explicit false remain valid. The
integer `bytes` field is checked against its original JSON number exactly,
rejecting fractions rounded to integers or underflowing to zero. It retains
float64 representation from the former map decoder, including large-number and
negative-zero serialization. No cache, deletion, allowed-root or busy-error
semantics changed.

Generated fields use alphabetical map order, with required slices retaining
null versus empty-array serialization in direct writers (the bridge accepts
only schema-valid arrays). Literal byte snapshots compare old maps and generated
responses, including row ordering, escaping, large numbers, negative zero and
false. Contract tests validate native and Next GET responses and real Python
inventory/removal producer replies. Both contract validators respect each
definition's explicit open/closed setting; unrelated open definitions remain
open. This is a partial delivery of #2839, not completion of all response models.


### DiskEstimate audit (#2839, Q49)

`jobs.DiskEstimate` is generated from the closed four-field definition: required
`paths`, nullable `estimated_bytes` and `available_bytes`, and `components`.
Component names remain dynamic and their values remain integers, without a
positivity or range constraint. Both nullable costs and component costs use
float64 to preserve the former map decoder's JSON bytes, including large numbers
and negative zero. Fields and component keys retain alphabetical order; direct
writers retain null versus empty arrays/maps.

The complete Estimate audit in `out/2839/estimate-audit.md` accounts for every
Python disk producer and shipped reader from v0.15.0 through v0.17.2 (including
v0.16.1 and v0.17.1). `preflight_resources._publish` emits exactly these four
fields, grouping planner disk rows by filesystem and merging dynamic components;
`_partial_disk` only nulls estimated costs. Resource planning, path filtering,
disk-shortfall diagnostics and scientific computations are unchanged. Current
and shipped `tools/Preflight.svelte` read all four disk fields and join paths
for display; `tools/estimates.ts` provides byte formatting and summary helpers.
Guided readers consume paths, estimated bytes and available bytes, not
components: v0.15.0 reads them inline in guided `Preflight.svelte`, while later
releases and current code use guided `estimate-format.ts`. Independent Tools,
batch, Classic proxy and CLI readers were audited separately; none needs an
unknown disk field.
Historical Classic proxies forward the body without interpreting disk fields.

**Decision:** close DiskEstimate under the existing owner-approved Q49 direction
after this complete audit. Previously schema-valid extra disk-envelope fields
now fail development-time validation and the two Python bridges. Dynamic
component names remain valid.

Both Estimate and alternate-output bridges validate and decode each member of a
`disk` array directly into the generated model. Original raw numbers enforce
exact integrality, rejecting rounded fractions, underflow and overflow without
narrowing accepted float64 integers to int64. Last duplicate fields and component
keys win; individual raw-field decoding prevents retained earlier map entries.
The enclosing estimate now requires `disk` to be an array or null.

### Estimates, diagnostics, download targets and reruns (#2839)

**Decision:** close `Estimate`, `Diagnostic`, `PublicDownloadTarget`,
`DownloadRerun` and `OfflineRerun`. The old map readers accepted arbitrary
objects. The bridges now reject unknown or missing required fields, wrong
types, unexpected nulls, invalid literals and malformed online-only digests.
The shared decoder reads the generated JSON tags, checks integer values before
rounding, and keeps the old float64 encoding and alphabetical key order.

`preflight.estimate` builds the same reply for `/v1/estimate` and alternate
output checks. `preflight_resources` adds resource numbers, steps, disk rows,
uncertainty and diagnostics. Submission, readiness, reference, caller, sex,
YFull and analysis-data checks supply errors and warnings. Only
`preflight_analysis_data.Asset.download_target` builds the nested download
selection. The helpers forward these fields unchanged. No producer adds an
undeclared field. Tools, guided and batch checks, library repairs, caller
selection and alternate output use these replies. The open `params` object,
repair-hint extensions, dynamic string or boolean download options, online-only
digest and references, removal list and explicit `retains_combined_kit: false`
all survive decoding. Optional empty strings, arrays and options remain present.

`job_rerun_plan.describe_rerun` returns either `kind: offline` alone or the
result of `public_download_plan`. That builder also supplies the plan for
`/v1/data/downloads` and `/v1/ref/downloads`. Go checks the helper and upstream
plans before using them. The rerun GET and CLI download review use the public
models; the desktop adds mode and approval separately. Next reads the consent
projection, not the public GET union. The native plan checks, licence display,
once-only approvals and online-only refusal replies are unchanged.

### Folder scan and import audit (#2839, Q49)

`jobs.LibraryScanFile`, `LibraryScanProposal`, `LibraryScanLimited`,
`LibraryScanResult`, `LibraryScanProgress` and `LibraryImportItem` are generated
from closed definitions. The server's `LibraryQuickScan` (also closed),
`LibraryDeepScan` and `LibraryImportResult` envelopes reference them.

**Producers.** `library_scan_helper._build_scan_runner` and `_enrich_proposal`
build every plan, proposal and file with exactly the schema's fields, plus the
private `fingerprints` map. `core/mygenomes/walk.py` supplies `limited`, the
skipped-link count and the three progress counts. `core/mygenomes/plan.py:apply_plan`
builds the four fields of each imported item. The quick reply, the streamed deep
plan and the import reply all use these functions. `plan_helper.py` forwards
them without additions.

**Readers.** `gui/next/src/library-edit.ts` declares the plan, proposal, file,
limit, progress and import types, and `FolderScanImport.svelte` reads them. These
declarations are identical in v0.16.0 to v0.18.0; v0.15.0 declares a subset.
The one declared field outside the schema, `merge_into_person_id`, is
set by the New UI itself and never sent by the server. The v0.15.0
`scan-model.ts` types belong to its separate `/v1/library/folder-scan` route.
The v0.15.0 and v0.16.0 desktop proxies forward the body unread. `library add` and `library scan` use
the core plan, not these HTTP responses.

**Decision:** close the seven definitions. The bridge and the deep-scan stream
now refuse missing, null, wrongly typed and unknown fields, unknown literals,
fractions and values below a schema minimum. The scan and import helpers ship
with the Go server, so no shipped helper output is refused. Compatibility
changes, all for replies no shipped helper sends:

- A quick scan without a plan or progress is an error; it used to return an
  incomplete reply, or null progress when cancelled.
- A malformed plan event fails a deep scan with "The scan failed."; it used to
  be skipped, leaving files or proposals out of the plan.
- An import reply without a valid item list is an error; it used to return the
  value unchecked. The import has already been saved at that point.

`preflight_library_scan.go` decodes by the generated struct tags: a field
without `omitempty` is required and other fields are unknown. Literals and
minimums are listed there, and a test compares them with the schema.
Numbers stay float64, and optional members are pointers, so every schema-valid
reply keeps the former map writer's bytes. Fingerprints stay outside the public
types in `LibraryScanPlan`. Import requests, including a legacy inline
`plan`, are still maps because they are requests, not responses.

Decoding and writing a plan of 50,000 files takes about twice as long as with
maps (0.32 s instead of 0.17 s in one benchmark), once per scan.


### Variant page audit (#2839)

`jobs.VariantPage` is generated from the closed four-field definition: required
`path`, `rows` and nullable `next_cursor`, plus an optional `disclaimer`. Each row
stays an open object, because its columns depend on the table and the query.

**Producers.** `server/queries.py:_run_variant_query` is the only one. It builds
exactly these fields for `query_variants` (a path) and `query_variants_from_stream`
(a saved file pinned by identity), and adds `disclaimer` when a row has an
ACMG column. `plan_helper.py:_handle_lookup` forwards the page without
additions. The fields are the same in v0.15.0 to v0.18.1. Go adds nothing.

**Go paths.** `RunLookupQuery` serves `GET /v1/variants`; `RunLookup` serves saved
tables at `/v1/jobs/{id}/variants` and `/api/next/jobs/{id}/variants`, and the MCP
`query_variants` tool. Both decode through `parseLookupResponse`, so every path
returns the generated type. Remote sessions get a separate projection without
`path` (`projectSavedArtifactForRemote`), which is not a `VariantPage`. Without
a native job manager, saved-table requests are forwarded to the job server and
its reply is not decoded.

**Readers.** The New UI's `ArtifactReader.svelte` reads `rows`, `next_cursor` and
`disclaimer`, identically in v0.15.0 to v0.18.1. The Classic UI has no variant
page reader. The v0.15.0 and v0.16.0 desktop proxies forward the body unread. The CLI's `lookup variant` pages come from `core/lookup`, which has
its own output format.

**Decision:** close `VariantPage`, following the Q49 precedent for audited
families; Q49 did not name it. Missing, null, wrongly typed and unknown page
fields, and rows that are not objects, are now an "Invalid lookup result"
error instead of being passed on. The helper ships with the Go server and no
shipped helper sends such a page.

Alphabetical fields keep the former map writer's bytes, and row numbers stay
float64 as before. `disclaimer` is a pointer, so an explicitly empty string is
still written. Tests compare local and remote replies with the former bytes.
