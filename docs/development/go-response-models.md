# Native response model generation

`scripts/gen_go_responses.py` reads
`src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json`.
The schema is produced from Python's transport records by
`scripts/gen_server_contracts.py`. Run `pixi run python scripts/regen.py` to
regenerate in dependency order, or add `--check` to either individual generator
to check its outputs without writing. Generation uses only Python's standard
library, not a Go schema tool or runtime validator.

`tests/test_go_response_models.py` checks freshness, repeat generation, stale
output detection and schema drift. The existing Go response contract fixtures
in `daemon/internal/server/response_schema_contract_test.go` still validate full
and minimal JSON values against the schema. Generated files include a digest of
their selected definitions so constraint-only changes also require regeneration.

## Generated inventory

`daemon/internal/jobs/responses_generated.go` owns these schema definitions (Go
names match unless shown):

- `OnlineOnlyDisclosure`, `WorkingCopyUsage`, `JobProgress`, `RepairHint`
- `JobError`, `FailureAdvice`, `JobInvocation`, `JobOrigin`, `JobQueue`, `JobInputs`
- `ReferenceDownload`, `JobEvent`, `JobSummary`, `JobDetail`, `JobHistoryUsage`
- `Job` → `JobView`, `OperationSummary`, `OperationDescription`
- `CoverageChromosome`, `CoverageSummary`, `LibrarySex` → `SexEvidence`

`daemon/internal/server/responses_generated.go` owns `Health`, used directly by
`/v1/health`. It also owns the `Operations` listing envelope, which references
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
optional string and flag fields keep their existing zero-value omission. Schema
string literals use Go strings (or existing named types), not runtime enum
validation. `RepairHint.params` retains `map[string]any` for string/boolean values
because Go has no union scalar.

`daemon/internal/library/responses_generated.go` owns `BrowseEntry`,
`LibraryBrowse`, `LibraryDisk` and `LibraryDisks`, used directly by the browse and
disk handlers. `GenomeSelection` and `DiskReservation` remain hand-written internal
records, not HTTP responses. The same generated file owns the mutation responses
`LibraryRevision`, `LibraryPersonCreated`, `LibraryPersonRemoved`,
`LibraryRegistration` and `LibraryFileMoved`. Mutation request structs remain
hand-written. `LibraryAvatar` is generated too; its timestamp remains `int64`,
its entity-tag field remains `ETag`, and its `Clone` method stays in `photo.go`.
`LibraryRemovableFile` and `LibraryRemovableOutputs` are generated and used by
the removable-output listing handler. Their required slice fields retain null
versus empty-array serialization. `DeleteOutputsRequest` remains a request;
`DeleteOutputsResult` is not present in the checked-in response schema.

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
`LibraryFile` remains an explicitly mapped, hand-written reference rather than a
generated definition; it contains internal metadata and differs from the schema.

Server `LibrarySuggestion` and `LibrarySuggestionEvidence` are generated too.
The existing comparison validation and cancellation APIs remain unchanged; the
HTTP handler converts their validated reports to the generated response types.
Alphabetical field ordering preserves the old map-backed JSON bytes, including
nested evidence. Integer-valued fields retain the validator's `float64`
representation rather than narrowing large numbers or changing negative zero.
Required nullable reasons remain pointers and required matches retain arrays.
Raw-byte snapshots compare the previous map writer and the generated writer.

## Exclusions and remaining work

This is a partial delivery of #2839 (Go response generation), not completion
of every response family:

- Library file inventory and readiness response structs remain hand-written in
  `daemon/internal/library`; library scan/import models and remaining response
  envelopes also await migration. The existing fixture/schema checks still cover
  them. `LibraryFile` has schema-only properties (`y_sex_evidence`,
  `sex_pending`, `sex_refreshing`, `person_sources_complete`, `active_job`)
  absent from its Go declaration. `LibraryReadiness` also has schema-only
  properties and different Go representations for repairs and possible sources.
  Migrating these requires preserving those existing wire differences explicitly.
- Other definitions (capabilities, estimates, rerun,
  working-copy lists and variant pages) remain in their existing writers.
- Request definitions included in the shared schema are not response models:
  `LibraryPersonCreate`, `LibraryPersonUpdate`, `LibraryConfirmation`,
  `LibraryPersonRemove`, `LibraryVisibility`, `LibraryBatchVisibility`,
  `LibraryPrimaryUpdate`, `LibraryFileOriginUpdate`, `LibraryOriginUpdate`,
  `LibraryFileMove`, `LibraryScanRequest`, `LibraryImportRequest` and
  `LibraryImportDecision`.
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

### Remaining open-shape preflight responses

Capabilities cannot be migrated solely by replacing the current map writer.
`PythonPreflightEvaluator.Capabilities` in `daemon/internal/jobs/preflight.go`
decodes into `map[string]any` and rejects only invalid JSON or a null object.
It accepts `{}`,
extra properties such as `{"extra":"worker"}`, and wrong field types such as
`{"logical_cpus":"unknown"}`. Generated schema structs would
add missing required keys, remove extras or change those values. Owner-approved
Q49 permits tightening capabilities after a producer/consumer audit; that family
is delivered separately. This operation-description slice leaves it unchanged.

The same object-only decoding applies to `Estimate`, `ListWorkingCopies`,
`RemoveWorkingCopy`, `LibraryImport` and variant lookup (`RunLookupQuery`). Quick
scan decoding uses a struct with map-valued plan/progress; deep scan messages also
retain arbitrary map properties. These families need a shape decision before
migration, not a runtime map fallback or an encode/decode/encode adapter. Rerun
GET returns the unvalidated description map; internal rerun-plan parsing is not a
validator for that public reply. Source-filtered and Next job lists use distinct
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
eight producer fields are in the schema. Current and shipped desktop readers
(v0.15.0, v0.16.0, v0.17.0 and v0.17.2) consume `op`, `params` and the optional
`destructive_allowed` flag; no reader requires an extra envelope field. Closing
the envelope removes formerly accepted empty/incomplete objects, null or wrongly
typed fields, unknown enum values and extra properties, not any shipped producer
output. Browser description fixtures now include the required fields.
