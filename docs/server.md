# Server mode: HTTP/JSON and MCP

`wgsextract serve` offers WGS Extract's operations to other programs on the
same computer: desktop apps, scripts and AI agents. It speaks either a small
HTTP/JSON API or the [Model Context Protocol](https://modelcontextprotocol.io)
(MCP), on stdio or over streamable HTTP.

Both are generated from the [typed Python API](https://wgsextract.github.io/wgsextract-cli/api.html): the same `*Params`
fields, defaults, config.toml settings, result manifests and error kinds as
the CLI. Commands on the typed API can be served unless they are explicitly
excluded. Use `GET /v1/ops` for the connected server's operation list and
`GET /v1/ops/{op}` for its parameter schema.

```console
$ wgsextract serve --allow ~/wgs
WGS Extract server on http://127.0.0.1:41873/v1
Token: 3q2Kx...
  (also in ~/.../state/server/server.json, readable by you only)
Allowed folders: /home/<user>/wgs
Try: curl -H 'Authorization: Bearer 3q2Kx...' http://127.0.0.1:41873/v1/ops
Stop with Ctrl-C.
```

On macOS and Linux, Ctrl-C or SIGTERM stops either HTTP server with exit
status 0 and removes its discovery file, even during the startup announcement.

## Security

The server runs analyses with your permissions, so it only answers programs
you start yourself:

- It listens on loopback by default. You can opt into another numeric
  interface with `server.listen` or `--listen ADDRESS[:PORT]`; see
  [Remote HTTP access](#remote-http-access).
- Every request except `GET /v1/health` needs `Authorization: Bearer <token>`.
  The token is new each time the server starts. It is printed to stderr and
  saved in `<state>/server/server.json` (mode 0600), along with the URL and
  process id, so local clients can find it. Discovery files are published
  atomically: an interrupted write cannot leave partial JSON or destroy
  an earlier server's discovery file. The file is removed when the server
  stops, unless a newer server has replaced it.
- Requests whose `Host` header isn't `127.0.0.1:<port>` or `localhost:<port>`,
  and requests whose `Origin` is a different site, are refused. This stops a web page
  in your browser from reaching the server through DNS rebinding or
  cross-site requests.
- **Paths are guarded.** Every path parameter must be absolute. Network and
  device paths (`\\host\share`, `//host/share`, `\\?\…`, `\\.\…`) are
  refused on every system before anything is opened, since Windows sends your
  sign-in credentials to any host whose share it opens. A path with a `..`
  component is refused (400 `usage`). A path must lie inside an allowed folder
  as written; only then are its symlinks resolved, and the result must lie
  inside one too. The allowed folders are those given with `--allow`, the
  `server_allowed_paths` setting, and the `dataset_library`, `reference_library`,
  `reference_genome_library` and `output_directory` settings. Of the settings, only the folders that exist
  are allowed; a missing `--allow` folder stops the server. Folders a
  command derives from a path are checked too: a `ref` FASTA in a
  `genomes` folder names the library above it, which must also be allowed.
  A leading `~` in a path is expanded before it is checked; a text value
  that may name a file (a region, an output name) must give it as an
  absolute path, without `~`. A symlink inside
  an allowed folder that points outside it is refused. That holds for the
  paths a request names; the files a command finds inside a named folder (a
  reference library's genomes, a model folder's weights, a checkpoint's
  files) aren't generally checked one by one. The yBrowse installer checks
  the paths it derives for snapshots, the liftover chain and its staging
  files, and the reference FASTA and its indexes.
  The guard limits what a client can name. It is not a sandbox against other
  programs running as you, which can change the allowed folders (for example
  retarget a symlink) whatever the server does.
- **Paths recorded in manifests.** `report` reads the outputs that earlier
  runs' manifests list. Run by the server, it reads only those inside the
  allowed folders, so a manifest can't lead it to other files.
- **Regions can't pass for options.** A `region` item that starts with `-`
  is refused (on the CLI and the API too), and commands pass regions to
  samtools and tabix after `--`.
- **Deleting needs an opt-in.** Requests that delete data a command didn't
  make are refused (403 `destructive`) unless the server was started with
  `--allow-destructive`: `reads unindex`, `library facts unset`,
  `bam remove-source`, `ref remove`, `data remove`,
  `library examples remove`, and `library remove` with `remove_outputs`. Over MCP, `reads_unindex`, `library_facts_unset`,
  `bam_remove_source` and `ref_remove` are offered only then, and their tools carry
  `destructiveHint`.
  Regenerating a command's own outputs (`restart`, `force_*`) isn't
  deleting in this sense. For loopback HTTP only, the narrower
  `server.allow_reference_removal = true` also allows `ref/remove`
  without enabling any other deletion. This setting does not opt in for
  MCP or a non-loopback listener.
- Parameters that name programs to run, such as `haplogrep_path`, or that
  hide paths inside other text, such as `indel_manifest`, can't be set by a
  request. They come from config.toml as usual.
- Supplied paths are checked before output inference can inspect an input
  archive. The server checks the effective output path at admission and
  again when the job starts. If no folder is chosen and `WGSEv6/` beside the
  lab originals is not writable or is outside the allowed folders, estimates
  report a blocking diagnostic (`path_not_allowed` or `output_not_writable`)
  and job submission refuses the request with HTTP 403 rather than diverting
  outputs elsewhere. See the [output location rules](standards/output-locations.md).
  Other host-only config defaults stay trusted execution settings;
  they do not become client-supplied paths.
- `ref get --url`, which fetches any URL, and `data get bootstrap`, which saves
  config.toml, aren't offered.
- Request bodies are limited to 1 MB and must be `application/json`. Unknown
  parameters are rejected rather than ignored.
- HTTP connection admission includes unauthenticated peers and defaults to 32
  concurrent sockets (`server.max_connections`). Excess connections close
  without allocating a request thread. Request headers and keep-alive idle
  connections have an absolute 10-second deadline (`server.header_timeout_seconds`);
  dripping bytes does not extend it. Completed headers cancel this deadline,
  so long job waits, event streams and file responses can continue.
- Over MCP, only read-only queries are offered unless you pass
  `--allow-jobs`. Without it, they save nothing: parameters that would save
  files (`outdir`, `table_format`, and `info`'s `detailed`, which saves the
  coverage table) are left out of the tool schemas and refused with
  `read_only`, and `info` runs with `cache: false`, so it reads an existing
  `<input>.wgse_info.json` but doesn't write one. Result cards are off, even
  with `--card` or `result_card = true`.
- Job records and logs (`<state>/server/jobs/`) are readable by you only.

## HTTP API

Responses are compact JSON, except viewer file bytes. Errors are
`{"error": {"code": "...", "message": "..."}}` with an HTTP status code:

| Status | Meaning |
| --- | --- |
| 400 | Bad parameters: `usage`, `bad_json` or `bad_length` |
| 401 | Missing or wrong token |
| 403 | A path outside the allowed folders (`path_not_allowed`), a request that deletes data (`destructive`), or a bad Host or Origin |
| 404 | Unknown operation or job |
| 409 | Cancelling a finished job, rerunning active work, unsupported resume, unavailable conversion or verification receipt, `in_use` during guarded removal, a stale library edit (`library_changed`), or a change of job server before the job was accepted (`workspace_changed`; refresh and try again) |
| 411 | Missing `Content-Length` on an operation submission |

A failed analysis is not an HTTP error. Its job finishes with status
`failed` and the manifest's `error`.

The installed Next desktop interface reaches these routes on the app's own
loopback origin. It authenticates to the app with its per-launch desktop
credential (`X-GFC-Token`); the app puts the CLI bearer on a separate server-side
request. This bridge only forwards catalog and schema reads, system/library
reads and guarded registration, preflight, typed operation submissions,
manifest and job reads, job cancellation, offline reruns and approved public
download resumes.
Operation submissions set `network: "off"` even when the desktop has permitted
network use elsewhere. Server path guards and destructive opt-ins still apply.
The bridge never forwards saved network permissions or arbitrary rerun query
parameters. For a supported public download, it shows the request recipients
and local destination before asking for approval. Off mode and pending
first-launch consent block the transfer; in Low mode approval covers just this
attempt. The bridge does not send sample-derived data or expose viewer files,
which have their own sessions. The separate review preview remains read-only.
Routes the installed CLI does not implement still return its normal 404.

For a first-time transfer in Next, the desktop host uses the guarded
`POST /v1/ref/downloads` contract for catalog genomes and
`POST /v1/data/downloads` for public examples
(one, by tag, or all), and selected annotation, VEP, and test-genome installers.
Review is offline and binds the selected files, origins, destination, and
transfer options to the request. The generic `/v1/ops/*` desktop bridge stays
offline; the browser cannot pass a source URL or request a network mode.
Resource removal other than guarded catalog-genome removal still requires
the server's explicit destructive-operation opt-in.
Missing reference folders can be created from Next if the CLI has allowed
their exact paths and the folders are inside the active users workspace.
The CLI also allows the missing My Genomes folder inside that workspace so
an approved example download can create it. Next does not create missing
external locations or replace config values.

| Request | Does |
| --- | --- |
| `GET /v1/health` | `{"ok": true, "version": ...}`; needs no token |
| `GET /v1` | Index and the allowed folders |
| `GET /v1/openapi.json` | The OpenAPI 3.1 document, also `wgsextract serve --openapi` |
| `GET /v1/library` | Read-only inventory of people and genome files in allowed folders |
| `GET /v1/browse?root=&path=` | Browse explicit allowed roots or one directory within a root |
| `POST /v1/library/register` | Associate an existing genome file with a person |
| `POST /v1/library/scan` | Loopback only. Scan a folder into proposed people and file origins; `depth` is `quick` (default) or `deep` |
| `GET /v1/library/scan/{id}` | Loopback only. A deep scan's progress and, once it finishes, its plan |
| `DELETE /v1/library/scan/{id}` | Loopback only. Cancel a deep scan |
| `POST /v1/library/import` | Loopback only. Add a reviewed scan plan to the My Genomes library |
| `POST /v1/library/people/{id}` | Rename a person or edit their note, relationship, or `first_tested` metadata |
| `GET /v1/library/people/{id}/removable-outputs` | Loopback only. List verified generated outputs (and sidecar indexes) that would be deleted with a person |
| `POST /v1/library/people/{id}/remove` | Remove a person and unassign their files, or delete explicitly confirmed generated outputs when `allow_destructive` is enabled |
| `POST /v1/library/people/{id}/primary` | Set a person's default alignment, VCF, or FASTQ file |
| `POST /v1/library/files/{id}/visibility` | Unlist or restore an existing file |
| `POST /v1/library/files/visibility` | Batch-unlist or restore multiple files without deleting them |
| `POST /v1/library/files/origin` | Mark one or more files as `lab` originals or `generated` outputs |
| `POST /v1/library/files/{id}/person` | Assign a listed file to another person without moving it on disk |
| `GET /v1/disks` | Free, total and job-reserved bytes for each allowed folder's filesystem |
| `GET /v1/ops` | Operations: `op`, `kind` (`query` or `job`), `destructive` when a request may delete data, and a one-line summary |
| `GET /v1/ops/{op}` | One operation and the JSON Schema of its parameters |
| `GET /v1/system` | Local compute capabilities |
| `POST /v1/estimate` | Check typed inputs and estimate resources without submitting a job |
| `POST /v1/ops/{op}?wait=S&card=1` | Start the operation as a job; the body is its parameters. `card` asks for its result card (or not), overriding `serve --card` and `result_card` |
| `GET /v1/jobs?status=&detail=1` | Jobs, newest last; `detail=1` adds lightweight job details |
| `POST /v1/jobs/analysis-batch` | Queue up to 128 offline jobs before any of the batch starts. Use a shared `op` for Library analyses or an `op` in each job for a mixed batch. Returns `{"ids": [...]}` in request order. |
| `GET /v1/job-history` | Saved job count and bytes, and the server's effective `min_jobs` and `max_bytes` |
| `DELETE /v1/job-history/{id}` | Loopback only. Remove one finished job record and log from history without deleting output files (`409 job_active` if queued or running) |
| `POST /v1/job-history/remove` | Loopback only. Remove selected (`{"ids": [...]}`) or all (`{"all_finished": true}`) finished job records and logs without deleting output files |
| `GET /v1/jobs/{id}?wait=S&full=1` | A job; with `wait`, block up to S seconds (≤600) for it to finish. On loopback, `X-WGSE-Job-Invocation: 1` includes the recorded CLI equivalent when available. |
| `GET /v1/jobs/{id}/coverage` | Loopback only. Coverage statistics from the job receipt and depth bands from its verified TSV, when available. |
| `GET /v1/jobs/{id}/events` | Server-sent events: status changes and progress; ends when the job does |
| `GET /v1/jobs/{id}/log?tail=N&max_bytes=B` | The last N lines of the job's log (default 200; 0 for all), optionally limited to the last B source bytes (default 0: no byte limit). `X-WGSE-Log-Truncated: 1` means earlier text was omitted. |
| `GET`, `HEAD /v1/jobs/{id}/log?raw=1` | The exact saved log bytes or metadata, with optional `Range: bytes=…` for a resumable download. Do not combine `raw` with `tail` or `max_bytes`. |
| `DELETE /v1/jobs/{id}` | Cancel a queued or running job |
| `POST /v1/jobs/{id}/rerun?resume=1` | Request a rerun with step resume, or a download-resume consent disclosure. CLI-only query options use an empty body; approved downloads use the JSON approval exchange below. |
| `GET /v1/jobs/{id}/rerun` | Inspect an offline rerun or guarded public download plan without starting a job |
| `POST /v1/ref/downloads` | Review a catalog reference-genome download offline, or start the reviewed transfer (`kind: reference`) |
| `POST /v1/data/downloads` | Review a public dataset, example or analysis download offline, or start the reviewed transfer (all other download kinds) |
| `POST /v1/jobs/{id}/alternate-output` | Check (`?check=1`) or submit an offline attempt with `{"outdir": "..."}`. Submission requires `X-WGSE-Job-ID`. |
| `GET /v1/manifest?path=&full=1` | A result manifest (`*.manifest.json`); `provenance` only with `full=1` |
| `GET /v1/variants?path=&gene=&rsid=&region=&clinvar=&min_confidence=&columns=&limit=&cursor=` | Rows of a `vcf export` output; see [Lookups](#lookups) |
| `GET /v1/report?path=&section=` | A sample's personal report; see [Lookups](#lookups) |
| `GET` / `HEAD` `/v1/viewer-file?path=` | Read a guarded file or byte range, only with `server.viewer_files = true` |

Review a download with `{"kind":"reference","id":"hs38"}` or with
`kind: "example"` and an ID from `library/examples/list`. The review reports
possible source origins, files, destination folders, and a cached byte estimate
or `null`. It sends no requests to those sources. To start, send the same
selection with the returned `plan`, `network: "low"` or `"full"`,
`allow_large_download: true` when in Low mode, and a new UUIDv4 in
`X-WGSE-Job-ID`. Neither custom URLs nor destinations can be supplied.
Catalog references go to the active inventory's reference library, not the
library of a separately configured input FASTA. Review and launch both read
the current config. If the destination changed, review the new plan; it must
still be within the listener's allowed roots. The server enforces its own
network ceiling, checks the plan again before the worker runs, and restricts
it to the disclosed origins. The desktop additionally
requires a short-lived, single-use approval tied to current app settings.
Detailed job listings include `reference_download` (catalog `code` and the
resolved `library` directory) for compatible catalog reference transfers. A
numeric install selector reports its resolved code here, while retries keep the
original single-mirror selector. The server resolves this metadata once when
admitting or recovering a job, and omits it if the saved path cannot be
resolved within its allowed roots. A new destination can be resolved from its
nearest existing directory. Jobs listings use the cached metadata. Next
matches those fields against the current inventory to resume a saved attempt
with `rerun_of`; a partial file with no matching job uses the standalone
catalog consent flow.

Operation names are the CLI command with `/` between words: `info`,
`microarray/identify`, `call/small`, `lineage/mt`, `library/facts/show`. Parameters
are the API's Params fields, for example:

```sh
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  "$URL/ops/call/small" -d '{"input": "/home/<user>/wgs/HG002.cram", "region": "chrM", "ploidy": "1"}'
# 202 {"id":"20260105-100425-986af7","op":"call/small","kind":"job","status":"running",...}
curl -N -H "Authorization: Bearer $TOKEN" "$URL/jobs/20260105-100425-986af7/events"
curl -H "Authorization: Bearer $TOKEN" "$URL/jobs/20260105-100425-986af7?wait=600"
```

### Form metadata and preflight

The parameter schema may include an ordered `x-ui-groups` list (group `id`,
fallback `label` and `label-key`) and field annotations `x-ui-group`,
`x-ui-advanced`, `x-ui-order`, `x-ui-label`, `x-ui-help`, and the corresponding
`x-ui-label-key` and `x-ui-help-key`. A field with a declared path kind also
includes `x-ui-path-kind` (`file`, `directory`, or `file_or_directory`), for
choosing a file or folder picker. For path arrays the hint applies to each
item. `x-ui-input-alternatives` lists independent groups of mutually exclusive
choices, including groups declared by the CLI parser. Each group is an array
of choices, and each choice lists its main field first and any settings
specific to that choice after it. Choosing a main field can clear fields
from the other choices in the same group. These annotations do not change
validation.
Clients can ignore them; put required fields in Essentials and others in
Options when an annotation or group is unknown.

With the same bearer token, `GET /v1/system` returns `architecture`,
`logical_cpus`, `memory_bytes` (capacity visible to the server), and `gpu`
(`NVIDIA` if a working local probe finds a device). Unavailable readings
are `null`. No serial numbers, device names, or hostnames are returned.

`POST /v1/estimate` accepts `{"op": "reads/sort", "params": {…}}`. It uses
the same parameter defaults, path and output-folder checks, destructive
permissions and network ceiling as `POST /v1/ops/{op}`. It does not start a
job, create output folders, stage working copies, or contact a download
source. `params` matches the parameters a new job would save, including its
resolved output folder and network mode. `working_copy_mode` is the server's
configured policy, not a prediction that a working copy will be used. Allowed-root
checks cover paths supplied in the request, the effective output folder and
bound destinations. Host-only defaults, such as a configured analysis FASTA,
do not become request paths. The response
includes `ready`, `diagnostics` (`code`, `field`, `severity`, `message`, optional
`path` and a typed `repair`), `steps`, and separate
`output_bytes`, `temp_bytes`, peak `memory_bytes`, `download_bytes`, `threads`,
and `wall_time_class` (`under_hour`, `one_to_four_hours`, `over_four_hours`).
Add `?check_dependencies=1` to include an offline check of optional tools
required by the selected operation and options. A missing tool adds a
blocking `tool_missing` diagnostic with its catalog ID in `tool` and, when
known, the Pixi environment or `jartools` group in `environment`. The
environment is informational and does not authorize an install. This check
never installs anything.
`disk` groups modeled demand by filesystem: each row lists its `paths`,
`estimated_bytes`, `available_bytes`, and byte counts in `components`. A
partial row can have components but no total. `unknown` names the dimensions
that are not estimated, and `uncertainty` explains assumptions and omissions.
Unavailable numbers are `null`; zero means no modeled demand. `download_bytes`
sizes identified public prerequisites and supported catalog installs using
local catalog pins or cached transfer sizes. A missing size makes the total
`null`. The figure describes one attempt and does not subtract partial
downloads or grant network permission.

Preflight reuses the CLI's read-only size, RAM and duration models. For
alignment conversion and variant calling it uses input size and available
local reference metadata, not a read scan. Model coverage depends on the
operation: for example, BAM/CRAM indexing has a size bound but targeted
microarray calling and VCF indexing don't, VEP on a VCF has a RAM estimate, and GLIMPSE2 needs local panel
metadata. Mixed callers, automatic runtime selection and alignment or
reference staging can leave part of the footprint unknown. The thread count
is the resolved setting, not a count of busy cores. A successful preflight is not a
reservation, integrity check, or substitute for validation by the operation.
For local BAM/CRAM input, preflight runs a bounded `samtools quickcheck`
and reads the alignment header without decoding reads. It also checks
VCF/BCF headers and BGZF end markers. These checks cannot verify every
record or detect corruption in intervening blocks.

Preflight selects the local FASTA by the job's own rules, so it checks the
FASTA the job will use. It opens no online-only file and no index over 8 MiB,
and lists at most 256 entries of a folder; reaching either limit first leaves
the reference unconfirmed. For a VCF whose header names no build, preflight
checks the FASTA the job would guess and warns (`reference_unconfirmed`),
since the job reads the VCF's records for its build and may use another.
Job admission names the online-only files of the FASTA the job will use, and
lists whole folders to find it. If it still can't confirm that FASTA, it names
the online-only files of every FASTA the job may use. Only if it can't list a
folder, or a `manifest.json` beside the input is over 8 MiB or not a regular
file, does it refuse the job (409 `reference_unconfirmed`) until the
unconfirmed reference is approved as described below.

A job that would read online-only files is refused with 409
`file_online_only`. Its body adds `online_only`, with the file names in
`files` and a `digest` of the list; `POST /v1/estimate` returns the same
digest as `online_only_digest`. To approve, send `allow_online_only=1` with
`online_only_digest` set to that digest. Admission lists the files again for
the approving request and refuses it with the new list and digest unless the
list is unchanged, so a file that went online-only in between, a different
FASTA or a moved file is never approved without being shown
([#2375](https://github.com/WGSExtract/wgsextract-cli/issues/2375)). Reruns,
alternate output folders and analysis batches take the same parameters; a
batch's digest covers the online-only files of all its jobs.

The digest also covers every folder or manifest that left one of a job's
FASTAs unconfirmed. `online_only` names them in `references`, and the
estimate returns the same names as `online_only_references`. A job with only
that issue is refused with 409 `reference_unconfirmed`, whose `online_only`
has no `files`. A job with both is refused with one `file_online_only` that
names its files and references under one digest, and its message also
explains the unconfirmed FASTA. So `allow_online_only=1` without the digest
approves nothing, and a reference that became unconfirmed after the person
approved the list is shown again before the job runs
([#2411](https://github.com/WGSExtract/wgsextract-cli/issues/2411)).

The approval covers only the files admission named. Reference discovery during the job skips other online-only
FASTAs and indexes and doesn't check their download checksums. When admission
couldn't confirm the FASTA (`reference_unconfirmed`) and the user approved
it anyway, a tool may still read the FASTA the job selects
([#2293](https://github.com/WGSExtract/wgsextract-cli/issues/2293)). For an online-only BAM, CRAM or VCF, whose header
admission doesn't read, admission names every online-only FASTA the job may
use. `reads align` and `reads realign` stop with an error rather than align to
an online-only FASTA from a library folder, which admission can't name; choose
that FASTA as `ref` instead.

The approval also names installed ancestry and PGS calibration assets and
reference files the job can select without downloading them, such as PhyloP
and GERP tracks, detailed GIAB masks, PharmCAT references, staged VEP assets,
and Clair3 model weights. Review also names online-only files that may be
read when resuming these reference downloads, including partial files and
checkpoints. If an online-only BAM header or VEP checksum manifest prevents
review from identifying the exact assets, it lists the online-only candidates
it can find without opening those files. These checksum checks refuse
unapproved online-only files even if they were local at admission. This does
not cover all library reads; for example, an annotation tool's reads of its
VEP cache may still download files.

Preflight reports missing or unusable sidecar indexes, declared sort order,
reference mismatches, and unknown builds or unconfirmed local FASTAs. An
older index is not necessarily stale: preflight checks what the index
describes rather than using timestamps alone. Diagnostics name the input
field and, where applicable, the file path. Errors set `ready` to `false`;
warnings describe uncertainty (for example, CRAM may embed its reference).
`repair` contains the allowlisted operation `op`, the affected file `path`,
and `params` for opening the repair with its input already filled in.
`repair_op` remains the operation ID for clients that only need navigation.
For example:

```json
{
  "op": "reads/index",
  "path": "/genomes/sample.bam",
  "params": {"input": "/genomes/sample.bam"}
}
```

| Diagnostic | Repair |
| --- | --- |
| `index_missing`, `index_stale`, `index_mismatch` | `reads/index` or `vcf/index` with the alignment or variant file. Not offered for a suspect shared short-name sidecar or an unavailable destination. |
| `alignment_not_coordinate_sorted` | `reads/sort` with the mapped alignment. |
| `variant_not_indexable` | `vcf/compress` with the non-BGZF VCF. Ask for a new output file unless the hint sets `new_copy: true` to queue a BGZF copy and index beside the original without overwriting. |
| `reference_metadata_unavailable` | `ref/index` with the local FASTA and `download: false` when a required `.fai`, `.dict`, or `.gzi` is missing and can be created beside it. This operation also makes an aligner index. |
| `reference_unconfirmed` | `ref/get` with the catalog `genome` code for an identifiable, missing public FASTA; `ref/index` for an identifiable local FASTA that needs indexing; otherwise `ref/list` to choose a reference. |
| `reference_missing`, `reference_mismatch`, `assembly_mismatch` against a selected FASTA | `ref/list` to choose a compatible reference. An assembly mismatch between input files has no automated repair. |

`ref/get` hints set `requires_consent: true`. They name what to review,
not permission to download: clients must use the public-download consent
flow and its `network` and `allow_large_download` flags before submitting. Preflight never runs repairs,
creates sidecars, or follows reference URIs in headers.

The `vcf/compress --new-copy` repair has no input-size cap. It appends `.gz` to
a plain VCF or uses `_bgzf.vcf.gz` for an ordinary `.vcf.gz` or `.vcf.bgz`.
For plain VCFs, preflight estimates space on the input's filesystem and
the active job reserves that estimate. For gzip inputs, the server reports
an unknown reservation on that filesystem; the expanded size is not known
without reading through the stream. The worker checks large inputs during
compression and must index the staged copy before publication. A damaged
or unsorted input leaves the source unchanged and publishes neither output.

An unreadable, empty, fragmented or truncated input (`alignment_quickcheck_failed`,
`variant_header_unreadable`, `variant_eof_missing`, `variant_truncated`) has no
safe index or compression repair. Choose an intact copy. Other path-specific
diagnostics (`input_unavailable`, `index_destination_unavailable`,
`index_check_limited`, `alignment_quickcheck_unavailable`, `alignment_header_unavailable`,
`alignment_sort_order_unknown`, `assembly_unknown`, `variant_reference_metadata_invalid`,
`relatedness_gvcf_unsupported`, `sample_mismatch`, `y_sex_unknown`,
`y_sex_forced`, `no_y_chromosome`)
describe barriers or unknowns without guessing a repair.

Editable Library responses can carry the same `repair` objects in
`file.readiness.repairs`, for an index, sort, BGZF copy or catalog
reference action. Basic Library responses do not disclose the repair's
absolute path. Opening a repair does not run it.

For an ordinary gzip VCF, Library and preflight offer a BGZF copy only
after reading through the gzip trailer and verifying its CRC and size.
A damaged stream reports `variant_truncated`; a stream that exceeds the
16 MiB inspection budget is unverified. Neither gets a copy hint.

Lineage and microarray preflight also report missing local Haplogrep trees,
Yleaf data, and the GRCh38-to-GRCh37 chain for microarray exports. These are local
availability checks, not verification of the full asset content. An ordinary
BAM does not need a FASTA for sampled coverage or Y haplogroup prediction.
Estimate and submission use the same bounded Y-lineage sex check. If it
finds evidence of no Y chromosome, the estimate includes a blocking
diagnostic and submission refuses the request unless you set `force`.
The worker can still find evidence the bounded check missed.

The loopback analysis-batch endpoint accepts two distinct request shapes:

- `{"op": "...", "jobs": [{"id": "<UUIDv4>", "params": {...}}]}` for
  `lineage/mt`, `lineage/y`, or `microarray`, with
  the same operation on every member.
- `{"jobs": [{"id": "<UUIDv4>", "op": "...", "params": {...}}]}` to choose
  the operation per member. This also accepts `call/small` (with the selected caller), `call/sv`,
  and `call/cnv`. Use `params.caller` on `call/sv` to select a specific caller.
  Review local caller readiness with `POST /v1/estimate?caller_checks=1`
  before submitting. Admission repeats those checks.

The endpoint checks every member before saving any job and forces every
member offline. The normal concurrency and output-folder locks apply.
After admission, jobs remain in the server queue if the client
reloads or disconnects. On `public_data_missing`, the server cancels only still-queued
members of the same batch, including the diagnostic reason in their saved
records. A running member isn't interrupted. Normal server shutdown still
interrupts work as it does for other jobs.

For `ancestry/relate`, set `require_pair` to check for at least two samples, which
can come from one joint VCF. Leave it omitted for single-sample QC.
A client can send `pedigree_records` instead of `ped`.
Each string is `INPUT,FATHER,MOTHER,SEX`: the first three columns refer to
one-based positions in `inputs`, with `0` for an unknown parent. Sex uses
PED codes (`0` unknown, `1` male, `2` female). Each referenced parent needs
its own record. The worker resolves sample IDs from the files. It skips
records it cannot map to one sample, and only checks explicitly recorded
parent–child pairs for expected relatedness. The generated PED is written
to a private temporary directory for the job and removed after use.

Warnings such as an unconfirmed local reference or possible disk shortfall
do not by themselves block it.

A submission can include `X-WGSE-Job-ID` with a client-generated lowercase
UUIDv4. The HTTP server advertises this as `"client_job_ids": true` in its
discovery file and `--ready-json` output. If the reply is lost, look up the
original job with `GET /v1/jobs/{id}`.
After reading the request body, the server returns `409` if that ID already
exists, without decoding the JSON or starting a second job.
A lookup that does not find the job is not proof that a submission still in
flight was rejected.

### Reference inventory and removal

Run `POST /v1/ops/ref/status` with `{"inventory_only":true,"network":"off"}` to get the current
library and local assets in `result.details`. `genomes` includes the FASTA,
BGZF, dictionary and aligner index flags and marks the configured FASTA and
any active aligner index build.
`annotations` distinguishes missing resources from files that exist but
still need an index. Then call `POST /v1/ops/ref/list`, passing
`details.referenceLibrary.path` as `ref` and leaving `remote_sizes` off, to
get catalog entries with `installed`, `unindexed`, `incomplete` or `missing`
status. An installed compressed FASTA has both `.fai` and `.gzi`. Local
sizes include aligner indexes, not just FASTA bytes. These checks do not
open FASTAs, download data or verify checksums.
If the library is not available, `{"catalog_only":true}` lists the shipped
catalog without checking a local path. Those entries have `unknown` status
and no removal token. `ref/status` still reports a separately configured
genome folder when that folder is accessible.

The Library includes an optional `ref` catalog code for a BAM or CRAM when
its locally read sequence dictionary identifies one catalog FASTA. The field
is absent for ambiguous or build-only evidence. Next uses it to list the
references known to be needed by Library files, without guessing from a build.

The HTTP discovery record advertises `"reference_removal": true` only when
the listener allows `ref/remove`. On a local desktop, set
`allow_reference_removal = true` in the `[server]` section of `config.toml`
and restart the app to opt in. Send the catalog `genome` code, explicit
library `ref`, and the selected entry's `removal_token` as `expected` to
`POST /v1/ops/ref/remove` only after confirming the user wants to
delete the FASTA, indexes and any partial download. The narrower opt-in
requires this token. If the file, genomes folder or active library changed, refresh the
inventory and ask for confirmation again.
The server refuses removals while any job is being submitted, queued or
running, and admits no other jobs until removal finishes. Removal also
refuses the configured `reference_fasta`, a dictionary it shares or an
active index build. This does not track references used by files outside the server's jobs,
so removing a reference can make their CRAMs unreadable until it is
reinstalled. Annotation and non-catalog FASTA removal are not offered here.

`POST` answers 200 if the job has finished by the end of `wait`, otherwise
202. A job record holds `status` (`queued`, `running`, `succeeded`,
`failed`, `cancelled` or `interrupted`), the latest `progress`, the
`exit_code` and `error`, and the operation's result manifest as `result`.
The manifest's `provenance` (tool versions and the full parameters) appears
only with `full=1`, to keep responses short.

Queued jobs in `GET /v1/jobs?detail=1` and `GET /v1/jobs/{id}` report a `queue`
with their current one-based `position` within the analysis or download lane,
their `reason` (slot limit, overlapping output folders, batch preparation or
shutdown), and a `blocking_job` ID when identifying a running blocker is
possible. Positions describe the current queue, not a start order or ETA: jobs
may start out of order if earlier jobs need a busy output folder.
Authenticated loopback callers may request `X-WGSE-Job-Inputs: 1` on these GETs
to include the recorded primary input paths and whether a sample was explicitly
selected. Normal job listings still omit parameters and input paths.

On authenticated loopback submissions, `X-WGSE-Origin` can supply
percent-encoded JSON with a `surface` (`tools`, `person`, `library`, `guided`,
`references`, or `batch`) and up to four display names in `people`. The
origin is optional and is for display, not proof of sample
identity. The server records batch positions and rerun links itself. Detailed
reads include the origin; names in it use the same local opt-in as input paths.
Local job logs start with the operation and submission context, including input
paths and the recorded command when available. Logs containing this local
context are not served by a non-loopback CLI listener, the Vite review
preview, or a remote New UI session. The installed desktop host serves raw
logs and their previews only to authenticated sessions on the same computer.

Do not put the desktop host behind a reverse proxy that connects over loopback
and rewrites `Host` to a loopback name. Such a proxy (including a Tailscale
Serve configuration that does both) can make remote clients look local. Use
the app's direct, explicitly bound address on a trusted private network.
Jobs with a recognized failure
include a `failure.reason` and, for missing dependencies, any recognized tool
names. The original diagnostic remains in `error`.

The installed Next UI reads saved job outputs through its authenticated desktop
host. Reveal accepts a job ID and opaque output receipt, not a path; the host
checks the current job snapshot, recorded canonical path and allowed folders
again before asking the operating system to show the file. A DNA-test result
names its Library person only after the recorded source still matches in path,
size and modification time. The result screen requests full provenance only
when its details are opened. Export guidance is local text, not an upload.

Failed jobs can provide `error.repair` and `error.repair_op` in the job
response. These are based on the artifact that failed validation (which may
not be the main input), not the name of the operation or the text of the
error. The result manifest is unchanged. Use `error.code` to identify the
problem without parsing `error.message`.

On an authenticated loopback listener, `GET /v1/jobs?source=<absolute path>`
lists the latest available successful job per guided ancestry, lineage or
conversion operation for that source. This query cannot be combined with
`status` or `detail`. The source and retained outputs must be in allowed
folders and match the job's recorded file metadata and sampled fingerprints.
Sample-selected jobs and results marked as multi-sample are not returned by
this file-only lookup. VCF and BCF jobs are returned only if the result
explicitly recorded a single-sample input. Ancestry and lineage reports from
BAM or CRAM require a matching source with complete single-sample read groups.
An output sample label does not count as selecting a sample from the source.
It returns `{"jobs":[]}` when no result matches. The response is a job summary
list: use `GET /v1/jobs/{id}` for metrics and output details. This is a history
lookup, not an integrity proof or a receipt for moving a source.

Operation submissions require `Content-Length` (use `0` for an empty body).
Requests using `Transfer-Encoding` are rejected with 400. The server closes
the connection if it cannot read the complete request body within 10 seconds.
It rejects duplicate security-sensitive headers (including `Host`, `Origin`
and `Authorization`), even on viewer CORS preflight. With `Expect: 100-continue`,
it checks the route, headers, authentication and body framing before inviting
the client to send the body.

The event stream keeps the latest 1,024 events per job for active jobs and
the 128 most recently finished jobs. Reconnecting with an older event ID
returns only the events still in memory. Older job records and logs are
subject to [retention](#job-history-retention). For retained jobs outside
the event cache, and after a server restart, the stream
sends just the job's final status, not its original events.
Job listings use a compact on-disk index rebuilt from the records on startup.
Event streams and requests waiting for unfinished jobs share at most half the
configured connection slots (rounded down, minimum one). With two or more
connections this leaves room for requests such as health and cancellation.
If the wait slots are busy, the server returns 503
`busy`; retry later or poll without `wait`. Stalled writes time out after
10 seconds.

Progress events and the job's latest `progress` share the same fields.
`step` is an identifier, not a display label. Journaled workflows report their
step names and `step_status` (`planned`, `running`, `skipped`, `succeeded`,
`failed`). A failed step may be recovered by the workflow; only the job's
terminal status determines its outcome.
Other work uses an operation or activity identifier. `stage` describes the
activity, and `message` is diagnostic text. If `fraction` (between 0 and 1)
is present, `fraction_scope` says whether it measures the whole job (`job`)
or only the current activity (`step`). A step reaching 1 does not mean the job
finished; use the terminal `status` event. Work without a measurable total
omits the fraction. Downloads identify the transfer by its destination name
(`download:<name>`) and can report `bytes_done` (including resumed bytes),
`bytes_total` if known, and `eta_s` for the current transfer when there is a
measured rate and a known total. Clients should not infer a job percentage from
elapsed time or the number of skipped steps.

On shutdown the server gives workers up to 30 seconds to stop, then allows
five more seconds for job records and cleanup. MCP drains connections and
tool calls within the same overall deadline. If storage is still blocked,
it stops waiting and logs a warning. A blocked workspace-marker deletion may
leave a stale marker that is ignored once the server exits. Keep stderr and any
configured run log writable; the shutdown deadline does not cover CLI logging.
A previous server keeps the job directory locked until its outstanding
writes finish or the process exits, so late
writes cannot replace records recovered by a new server. An HTTP/JSON server
restart preserves saved final records and marks saved queued or running jobs
`interrupted`. If cleanup also stalls, the discovery file can be left behind;
the next server replaces it on startup.

### Library and disk inventory

The optional `root_diagnostics` array describes allowed scan folders that could
not be used, including unreadable subfolders. `reason` is `link`, `missing`
or `unreadable`. Only the local full-path view (`include_unlisted=1`) includes
`root` and an optional `suggested_folder`; other views expose only the reason.
Link suggestions read the first link's stored target and never approve or open
it. A missing configured My Genomes folder strictly inside an existing workspace
is treated as not yet created; this exception does not apply to other allowed
scan roots.

If a folder is unreadable, the server returns the readable folders without
caching the incomplete scan. If permission is denied for `lost+found` directly
at a filesystem or drive root, the server skips that folder without a warning
and can still cache the scan.

The service does not record whether that My Genomes folder existed before.
Renaming or removing it, or losing a drive mounted there, can therefore leave an
empty library without a missing-folder notice while the workspace remains
accessible. An unmounted drive whose empty mount folder remains can also look
like an empty library. Stale inventory omits diagnostics until fresh revalidation
completes.

`GET /v1/library` returns `people`, `unassigned`, `unlisted`, `truncated` and
an opaque `version`. A person has `id`, `name`, `files`, an optional `note`
and an optional user-entered `relationship`. A person found from
a folder also has `folder`, its path from the allowed folder's name (for example
`people/ladan`); the local view (`include_unlisted=1`) adds its full `location`.
By default a file belongs to its nearest folder, up to the allowed folder, that
isn't a category folder: folders named for file types, DNA-test vendors,
processing or provenance (for example `cram`, `vcf`, `microarray`, `vep_output`,
`other`, `*_out`, `work_*`, `original-*`, dates and UUIDs) are skipped, so
`ladan/cram/ladan.cram` belongs to `ladan`. The person's name is tidied from
that folder (`ken-mcdonald` becomes `Ken McDonald`; mixed-case names keep their
case). Cache folders and long hexadecimal folder names are also skipped.
When every candidate is a category folder, the containing folder is used as
written, except that files without a person ancestor remain unassigned when
they sit directly in a people container or inside a tool output, cache or
digest folder. Reference-library layouts and DNA-test header templates are not
scanned as personal genomes. A file below the person folder has a `folder` field with that
subfolder path. An enclosing folder with `wgsextract.sample.toml` groups
its descendants, until another workspace is found. IDs are opaque and stable
while the folder or file stays at the same path.

Each file has `id`, `name`, `kind` (`BAM`, `CRAM`, `VCF`, `gVCF`, `FASTQ`, or
`RAW`), `size_bytes`, and `status`. `ready` means the file is listed, not that
it passed format validation; `needs_fix` marks a known blocking problem.
Optional `build`, `depth` (mean coverage) and `sex` can come from an existing
sample workspace. For an alignment, the latest successful whole-file coverage
job with a mean depth takes precedence, even outside a sample workspace.
The Library indexes those receipts and checks the recorded source path, size,
mtime and fingerprint before exposing `coverage` and `depth`. Regional, BED
and bands-only jobs do not replace the whole-file summary. A sampled mean
has `depth_estimated: true`; sampled breadth alone does not make the mean
sampled. The job coverage route reads breadth and depth from the result
document. It reads depth bands only from that job's recorded `coverage_bins`
TSV in the allowed folders, after verifying its identity and limiting the read
to 1 MiB. A changed or unsupported table does not suppress the other statistics.
A cached, bounded header read can identify the build
and, when the sequence dictionary identifies one catalog FASTA, `ref`
(the reference code). If several FASTAs share the same sequence names and
lengths, a header URI or complete checksums compared with local dictionaries
can identify the copy. `readiness.catalog_reference` reports the status of the
identified copy. If the match is ambiguous, it reports `installed` only when
at least one copy not ruled out by checksum evidence is installed and
otherwise stays unknown.
`reference_download_bytes` comes from the existing local size cache
for an identified copy. These facts do not validate local alternatives or
fetch size information.
`readiness.index` reports `present` or `missing` for
alignments and BGZF variants, without validating the index. For alignments
with a recognized sort order, `readiness.coordinate_sorted` reports what the
header declares. Missing facts are unknown or inapplicable. Use preflight to
check what a specific operation needs, including a usable reference or index.
`readiness.index_blocker` explains why an adjacent index cannot be made
(for example, a read-only folder or a VCF that needs BGZF compression).
`readiness.quick_compress` marks a valid plain `.vcf` of at most 16 MiB
that can get a new `.vcf.gz` and index beside it. Contig blocks must be
contiguous and positions must not decrease within a contig. The size limit
keeps batch repairs short. Comparisons against an existing sibling also
cap its compressed size, with room for BGZF block overhead. Submit `vcf/compress`
with `new_copy: true` to require both outputs and refuse to replace any
existing file. The successful job records the original as the copy's source.
`compressed_copy_id` points to a visible sibling in the same Library group
whose BGZF contents match the original. Next groups them in one row. If the sibling needs
an index, the index is offered instead of another copy.
New indexes and compressed copies inherit the source's read bits, subject
to the process umask. They never add group or other write access.
`readiness.variant_problem` explains unusable VCF input. The Library only
checks the bounded VCF header (up to 16 MiB) and BGZF terminator.
`readiness.variant_check_pending` means that
review or `/v1/estimate` can run a bounded local scan of the final VCF record.
The server stores that verdict in its private Library state and reuses it
only while the file stamp and diagnostic rules match. The Library skips this
check for hidden VCFs. Empty trailing contigs are evidence only when the
final record stops more than both 1 Mb and 1% short of a known contig length
and at least one of the empty contigs is a primary chromosome (1–22, X, or Y)
or is declared longer than 1 Mb. Even if the final record is complete,
indexing is refused without the marker.
Listed local Library rows include an opaque `generation` that changes when the
file stamp changes, so clients can keep outcomes attached to the original copy.
The authenticated local Library may report `readiness.possible_source_names`
for a cut-off merge or concat whose header names Ready files with compatible
sample columns in the same person's Library. These are possible inputs, not
proof of identical content. Header paths are never followed or returned.

`source_ids` and `result_ids`, when present, identify related files in the
same response. The server uses this workspace's successful job manifests,
matching resolved local paths, sizes and modification times. A result file's
`job` identifies the latest matching successful attempt that made it. The
server omits relationships to absent files, including unlisted files unless explicitly
requested. `sources_complete` indicates that the recorded source identities
were all matched in this view. It does not prove sample identity.
`person_sources_complete` marks complete lineage eligible for a person page.
It is `false` for sample-selected results or when a genomic input or output
lacks evidence of a single sample. A `sample` value that only labels the
output (for example, in `reads merge`) is not sample selection. Next withholds
inferred result ownership without changing a file's folder grouping or explicit
assignment. Saved alignment sample lists name known samples but do not prove
every read group has an SM tag. The server checks completeness separately
from a bounded header after verifying the saved path, file metadata and
fingerprint. For CRAMs this check is local to Library lineage; shared artifact
facts remain unchanged. Library requests reuse that evidence for files still
in the inventory while their file stamps match. The inventory
does not run tools, scan intact genomes end to end for readiness or lineage,
create workspaces or indexes, or send file contents anywhere.
RAW finds `.raw` files, text with a recognizable microarray header and common
vendor ZIP names.

The scan ignores hidden and temporary entries, symbolic links and junctions
beneath the allowed roots, and unreadable entries. It reports `truncated` if it
skips a deeper subtree or reaches its entry/file budget. Limits per request:
eight directory levels below each root, 20,000 entries and 2,000 files.

On Windows and macOS, library scans don't open files marked online-only by
the filesystem. Library imports refuse a selected online-only file; make it
available on this device before adding it.

The local view includes a `selection` on a listed file if it can be
registered through an explicit browse root. It has the same root ID,
root-relative path and file version as a browse result; pass them with the
library version to register it. Intake also matches the selection's file version
to the local inventory before using its build or readiness facts in review.
The default listing does not expose this selection.

The local view may also attach `active_job` to an unchanged alignment input
of live realignment work. This is a link to the current job, not proof that
an output exists. After restart or completion, only verified result/source
relationships from the saved job history remain.

The Library can report `caller` from recognized VCF header declarations and
`kit` (vendor and declared chip, when present) plus a declared `build` from a
plain or gzipped raw microarray header. It reads a bounded prefix offline and caches
the facts against the file stamp. It does not derive these labels from filenames
or inspect raw microarray ZIP contents.

`GET /v1/browse` without parameters returns the folders explicitly enabled
by `--allow` or `server_allowed_paths`; implicit reference, output and
My Genomes folders aren't included. Pass a folder entry's `root` and `path`
as query parameters to browse it. A response contains `entries` (`root`,
root-relative `path`, display `name`, and `kind`) and `truncated`. Each entry
is a directory or a supported genome file. File entries also include an opaque
`file_version` for registration, based on file metadata and up to 12 KiB of
sampled bytes. No file contents are returned. The server lists a single folder
at a time, skips hidden and temporary entries, and does not follow symlinks
or junctions. It examines up to 2,000 entries per request. Absolute paths
aren't needed or accepted.

To register an existing file, send its `root`, `path` and `file_version` from
the directory listing with a library `version` and exactly one of `person_id`
(from `GET /v1/library`) or `name` (to create a new person). The response contains
`person_id`, `file_id`, and a library `version`. Unless `refresh_required` is true, use that version
for the next file in the same reviewed selection. Do not fetch a newer version
and continue automatically if the server reports a conflict. An exact replay
of a receipt saved by an older server may omit `version`.
The assignment overrides the automatic folder grouping for that file.
If the selected file changed since browsing, choose it again (409 `file_changed`).
The server checks the file size, modification time and sampled bytes before
reusing an assignment. A replacement with a different fingerprint reverts
to automatic grouping and must be assigned again.
Registering does not move, copy, index or upload any genome files. It does
not infer a person's identity.

Library edits require a token on a loopback listener. The server's state
directory must be outside the allowed genome folders. Every edit, including
registration, takes the `version` from the inventory the user reviewed. If
another client has made an edit or the scan has changed, the server refuses
the request (409 `library_changed`). Refresh the inventory and review the
change again; don't resubmit with a new version automatically. An exact
retry of the latest successful registration can recover its receipt
without making another edit, if its replay receipt was persisted. A registration
with `refresh_required: true` may have no replay receipt; refresh instead of
retrying it (a retry can return 409 `library_changed`).

The display limit doesn't prevent registration or reassignment. For incomplete
lists, the server checks for additional person catalogs, including nested
person folders. The `library` section of the
[shared limits](https://github.com/WGSExtract/wgsextract-cli/blob/main/policy/defaults/limits.json)
sets the check's depth, folder, byte and time limits (`max_ownership_depth`,
`max_ownership_folders`, `max_ownership_bytes` and `ownership_timeout_seconds`).
An unreadable folder or catalog only blocks an edit if it contains
the file, is the requested destination, or a record links it to this file.
If the check can't finish, the server returns 409 `library_truncated` before
writing, with the affected `path` and a `reason`: `unreadable`, `online_only`,
`link` or `limit`. Check access or reduce the number or size of the catalogs
before trying again. Without a My Genomes root, the registry assignment takes
precedence and catalog files stay unchanged. Deleting outputs still requires
a complete file list.

If a catalog save or the registry update fails, the server restores the
catalogs it already changed. It checks for intervening edits under the catalog
lock. An editor that ignores the lock can still overwrite a change or lose
its own changes between the check and the file replacement. If the server
stops during an edit, it can't undo catalog changes already saved.

If the server can't restore a catalog or remove a newly created folder,
it returns 500 `ownership_restore_failed` for a move or registration, or
`catalog_restore_failed` for other edits. The `path` field lists the affected
catalogs or folders, separated by semicolons. Refresh the Library and review the changes
before trying again. Restoring a catalog doesn't recover deleted outputs.

If the scan finds another catalog claiming the file, the Library marks it
with `ownership_conflict: true`. Only the nearest enclosing catalog can claim
a file by folder location. An explicit record or primary in any catalog
still counts. When the list is incomplete, another claim may be outside the
scan. Choosing the displayed owner again releases other claims found by
the scan or the additional check. A catalog below the ownership depth limit
must appear in the regular scan for the server to update it.

- To rename a person or change their note, send `{version, name, note}` to
  their edit route. Use an empty string to clear a note.
- To remove a person, send `{version, confirmed: true}` to their removal
  route. Their files become unassigned, and the same folder group doesn't
  recreate the person automatically. No genome files or results are deleted.
- To also delete a person's generated outputs, the server must allow
  destructive requests. Preview them with `removable-outputs`, then send
  `{version, confirmed: true, delete_outputs: true, delete_file_ids}` to the
  removal route. Lab files are never deleted. Before unlinking, each file is
  verified inside its allowed folder without following symbolic links and
  checked against the stamp reviewed in the preview; a file that changed or
  disappeared meanwhile is refused (409 `library_changed`), and an OS unlink
  failure returns 500 `delete_failed`. If removal or `POST /v1/library/outputs/delete`
  fails after deleting files, `error.deleted` lists the paths already deleted,
  including any deleted indexes. Refresh the library before trying again.
- To unlist a file, send `{version, confirmed: true, listed: false}` to its
  visibility route. This hides the file's location, including on later scans,
  without altering the file or its association. To see the hidden entries on
  the local server, request `GET /v1/library?include_unlisted=1`; otherwise
  `unlisted` is empty. This local view adds the filesystem `location` so you
  can distinguish files with the same name. Send `listed: true` to restore an
  entry. A replaced file doesn't inherit the previous manual assignment, and
  restoring a file doesn't change future automatic grouping.

Library mutations, including direct output deletion and folder-scan import,
return `refresh_required: true` when the write completed but the following
inventory refresh or cache invalidation failed. Direct output deletion also
returns this saved result if the subsequent registry cleanup fails: the files
are already deleted even though metadata cleanup could not finish. Committed details (`deleted`,
`imported`, person and file IDs as applicable) are retained. The required
`version` field then contains the **stale pre-commit inventory version**, not
proof of a fresh scan or a version for another write. Do not replay the saved
mutation or use this receipt for undo: refresh the inventory and review it.
Following guarded edits and deletes reject that stale version with 409
`library_changed`.

Folder imports compare the requested version before reserving a new guarded
registry revision and starting their callback, including merges invisible in a
truncated inventory. A stale request returns 409 `library_changed` without
changing the registry or its saved registration receipt. Once the version is
accepted and reserved, a callback failure also consumes that reviewed version;
refresh before trying again. If the registry reservation fails, no import
callback runs and the request fails rather
than claiming a saved result. All shipped native server modes configure a registry
(explicitly, or under the workspace/app-support directory); constructing a native
library service without one is unsupported for edits, including imports.

If a newer inventory refresh replaces a pending one, the app waits for the newer
result rather than displaying a failed-refresh notice for the replaced read.
An actual failed refresh keeps the saved notice and Refresh library button.

Otherwise, person and visibility edits return the resulting `{version}`, which
can also be used for an immediate undo of unlisting. Edits can write the private
registry and person catalogs; these operations make no network calls.

`GET /v1/disks` returns one entry per filesystem containing an allowed
folder. `id` and `name` use the first allowed path on that filesystem.
`free_bytes` and `total_bytes` are live filesystem capacity, not estimates.
`reserved_bytes` is the sum of estimated output and temporary budgets for
running jobs on that filesystem, or `null` if one or more running jobs
could use it but lack an estimate. `known_reserved_bytes` and
`unestimated_jobs` report what is known even then. Only allowed filesystems
are reported; add a separate scratch filesystem explicitly to see it.

The budgets use the same local resource planner as preflight checks for
sorting, conversion, and supported alignment and realignment modes. Plans
that depend on read inspection or a worker's backend choice stay unknown.
Budgets neither allocate space nor
prevent a submission. A growing partial already reduces `free_bytes`, so
do not subtract the whole budget from it. Queued and finished (including
cancelled/interrupted) jobs do not reserve space; leftover partials still
count toward filesystem use. Restart recovery does not restore reservations
for interrupted jobs. Both endpoints require the server token; the
responses may reveal private names and metadata.

Folder-scan failures preserve their existing HTTP status and error code
(`path_not_allowed`, `not_found` or `usage`); there are no `folder_*` codes.
A failure after folder admission may also return `folder_diagnostic` beside
`error`, with the same fields as an inventory diagnostic. Requests refused
on path text alone retain their original scope advice and receive no extra
filesystem inspection. Admission provenance is internal to the helper bridge,
never a client request field or HTTP response field.

On loopback only, `POST /v1/library/scan` scans one local folder in an
allowed folder (`path`), grouped by `layout` and `origin_mode` as
`library scan` groups it, and changes nothing. The plan it returns goes to
`POST /v1/library/import` once the user has reviewed it. A scan never follows
a symbolic link or junction and counts the ones it skips in `skipped_links`.
The scanned folder must still resolve into an allowed folder once the scan
holds it open. On macOS and Linux every file is opened beneath its held
folder, so a link swapped in mid-scan fails the open. Windows names folders
by path: a file opened through a junction swapped in mid-scan must still be
in an allowed folder, but a folder swapped for one after its check is
listed, so names and sizes from outside can reach the plan. That needs a
concurrent local writer in the scanned folder. The allowlist checks paths,
not every name for an inode: a hard link inside an allowed folder is a regular
file there and can be scanned and imported even if another name for it is
outside the allowlist. Only allow folders whose writers you trust.
On Windows and macOS, if a file is online-only or its read is refused to
prevent a download, the scan uses its name to propose it with `online_only`
and leaves it unticked; other files are still scanned. A scan skips the
My Genomes library, reference libraries and the DNA-test header templates.

- **`quick`** (the default) stops 8 folders deep, after 10,000 folder entries
  or after 500 genome files, and answers 200 with the plan and `scan_id`. When it stops
  early, `limited` names the `reason` (`depth`, `entries` or `files`) and the
  `limit`.
- **`deep`** has no file limit and stops 64 folders deep or after 2,000,000
  folder entries. It runs in
  the background: the request answers 202 with a `scan_id`, `state` and
  `progress` (folders, entries and genome files so far).
  `GET /v1/library/scan/{scan_id}` reports the same, with the `plan` once
  `state` is `done` (or `error` once it is `failed`), and `DELETE` cancels it.
  One deep scan runs at a time; starting another cancels it, and the new one
  waits for the cancelled one to stop. None survives a server restart.

Both quick and deep plans can exceed the 1 MiB request limit. The server
retains one completed quick plan independently of the deep scan. A retained
plan is released on import, discarded with `DELETE /v1/library/scan/{scan_id}`,
or replaced by the next successful quick scan or, for a deep plan, the next
started deep scan. Completed plans expire after 30 minutes and are dropped
on the next scan access. Import by `scan_id` sends only the user's `decisions`.
Each decision names a proposal by `key`, the person by `person_id` (or `name`
for a new one), and the files it gets by the `id` each file has in the plan,
listed under `lab` or `generated`. A file moved to another proposal is listed
under that one. One import names at most 50,000 files; more is a 400. The
server checks that selected files in a retained plan still match the files
it found at scan time, including those identified by suffix alone. Legacy
clients can still send an inline `plan`, subject to the same request cap.

For **either depth**, take `version` from `GET /v1/library` **before** the
scan POST and keep that exact version through review. Send it with the import.
Under its library lock, the server checks that the submitted version matches
both the current library and the version recorded when the retained scan
started. A library refresh does not change the version of a plan already
made or in progress. On 409 `library_changed`, refresh the library, then scan
and review again; do not retry the old plan with the new version. Also scan
again on 404 `not_found` (a retained plan expired or was imported, discarded
or replaced) or 409 `conflict` (the deep scan has no plan to import).

On loopback only, `POST /v1/library/suggest` accepts `root` and `path` from
the browser listing and a client-generated lowercase UUIDv4 as `id`. The
request never registers a file. `DELETE /v1/library/suggest?id=<id>` cancels
that comparison, including if the cancellation arrives before its submission.
Only one comparison runs at a time, with a 12-second deadline and no network
access. It examines up to 1,000 library entries and compares up to six other
files. It only opens small single-sample VCFs (plain or gzip, at most 4 MiB on
disk and 8 MiB uncompressed) on local storage, using already installed, verified Somalier panels
from the configured reference library. It does not install a missing panel or
write anything beside a genome. Pair summary statistics, not genotypes, are
cached privately in the server's state directory against both file fingerprints
and the panel version.

The answer has `status`, `reason`, `compared`, `matches` and `incomplete`.
`match` and `ambiguous` return ranked people from eligible files along with
jointly callable sites, autosomes represented, opposite homozygous genotypes
and a Somalier relatedness score. The comparison requires at least 500 shared
sites across five autosomes, diploid calls with depth ≥8 and genotype
quality ≥20, and callable reference genotypes in both files. Calls can be
unfiltered (`.`) or `PASS`; `RefCall` counts only for explicit `0/0`. A score of 0.75
or higher signals strong genetic similarity, not a probability of identity:
identical twins may be indistinguishable and close relatives may be similar.
`no_match` describes only the eligible files compared; `insufficient_data`
means the server couldn't make that judgment. `incomplete` flags skipped files
or a limit, even if a suggestion was possible. Review the evidence and choose
the person before sending a separate registration request.


### Lookups

The server answers three read-only lookups itself, without a job, over HTTP
(`GET /v1/manifest`, `/v1/variants`, `/v1/report`) and MCP (tools
`read_manifest`, `query_variants`, `report_section`). Their paths must be in
an allowed folder.

Manifest and report JSON files are limited to 16 MiB.
Manifest and report readers check the document identifier and the object
containers they use, not the complete writer schema. Returned field values remain
opaque rather than being coerced or cast to canonical writer models.
Canonical result/report writer records are generated separately for clients in
`gui/app/shared/generated/result-records.ts` and `report-records.ts`; those
complete contracts must not be substituted for compact or unvalidated loaded
documents in server responses.
Manifest lookups preserve unknown fields and their values, except that
`provenance` is omitted unless `full=1`. Report responses project a header with
the report file's `path` plus `generated`, `sample` and `disclaimer`; other
top-level report fields are omitted, even when requesting a section.
Without `section`, each section is projected to only `status` and `summary`.
With `section`, all fields of the selected section, including unknown extension
fields, are merged into that projected header (section fields win on key
collisions).

- **Variants.** `path` is a [`vcf export`](variant-table.md) output:
  `*_variants.sqlite`, `.tsv` or `.parquet` (needs pyarrow). The filters
  combine: `gene` (symbol), `rsid` (one rsID), `region` (`chr1`,
  `chr1:1000` or `chr1:1000-2000`, named as in the table), `clinvar` (a
  ClinVar significance term such as `Pathogenic`, case-insensitive) and
  `min_confidence` (`low`, `moderate` or `high`). `columns` picks columns
  (comma-separated over HTTP); empty values are left out. An answer has at
  most `limit` rows (default 50, at most 1000); pass its `next_cursor` as
  `cursor` for the next page. The SQLite database is fastest: it uses its
  gene and position indexes, and starts a page at its cursor. A TSV or
  Parquet table is read from the start for every page, so use SQLite for
  paging through large tables. Each query has a scan budget of one million
  visited rows and a 10-second processing deadline, checked between reads.
  SQLite also interrupts long internal scans. If a query returns `query_limit`,
  try an indexed gene or region filter on the SQLite table.
  A page whose rows have automated ACMG classes
  (`acmg_*` columns, from [`health acmg`](acmg.md)) also has `disclaimer`: they
  are research only, not a diagnosis. Boolean query parameters take
  `true`/`false`, `yes`/`no` or `1`/`0`.
- **Report.** `path` is a sample folder, whose newest
  `*_personal_report.json` is read, or the report JSON itself (run the
  `report` operation first). Without `section`, the answer lists each
  section's `status` and `summary`; with `section` (for example
  `pharmacogenomics`), it is that section in full, with its findings.

```sh
curl -H "Authorization: ******" \
  "$URL/variants?path=/home/<user>/wgs/HG002/HG002_variants.sqlite&clinvar=Pathogenic&min_confidence=high"
# 200 {"path": "...", "rows": [{"chrom": "chr17", "pos": 43094464, "gene": "BRCA1", ...}], "next_cursor": null}
```

### Jobs

- **Bulk details.** `GET /v1/jobs?detail=1` returns the same rows and status
  filter as the compact list, plus job kind, progress, error, start/cancel
  times, output and warning counts, and whether the operation supports
  step resume. It does not include parameters or result manifests; fetch the
  individual job for those. The list includes saved jobs after restart.
- **Rerun and resume.** Rerunning leaves the original job unchanged and
  records its ID as `rerun_of` on the new job. It checks the current allowed
  folders before starting and rejects queued or running jobs with
  `active_job`. `resume=1` is available only for interrupted workflows that
  support step resume; it clears the saved restart and forced-step options.
  Other requests retain their analysis parameters and can still reuse steps
  under those parameters. Analysis reruns start offline unless the caller
  explicitly approves a fresh, scoped download plan. No saved network mode,
  download flag, or large-transfer approval is reused. Desktop
  clients can check for `"offline_job_rerun": true` in HTTP discovery and
  `--ready-json` before sending offline reruns. Rerun lineage is kept beside
  the job record so older versions still read both attempts if you roll back.
  HTTP discovery also reports `concurrent_job_events`; use job snapshots
  rather than an event stream if only one connection is available.
- **Rerun request options.** In CLI-only mode, POST accepts `resume`,
  `offline`, `review`, `allow_online_only` and `online_only_digest` as query
  parameters with an empty body. Flags accept only `0` or `1`; each parameter
  may occur once. `review=1` requests the public-data review for a failed or
  interrupted analysis and cannot be combined with `resume=1`.
  `online_only_digest` requires `allow_online_only=1` and a nonempty, lowercase
  64-digit hexadecimal digest. `offline` is a compatibility flag: either value
  leaves ordinary dispatch offline and neither bypasses a download consent
  response. Omitting every option requests an offline rerun.
  POST does not accept `full`, `download`, `allow_large_download`, `plan` or
  `network` query options. Fetch the new job separately with `full=1` for its
  parameters and provenance. `download=1` remains a GET plan-review option,
  not a POST download approval.
  Alternatively, POST a JSON object with required boolean `resume` and optional
  `review`, `approval`, `allowOnlineOnly` and `onlineOnlyDigest`, without query
  parameters. The desktop requires this JSON form and rejects query options.
- **Alternate output.** A failed or interrupted Align, Realign, BAM sort or
  microarray job with a saved output location can use `alternate-output`.
  Choose an empty or new allowed folder. The server resolves aliases and
  checks the destination again at
  submission, keeps the saved parameters on the original job, and does not
  copy transfer approval or forced-step options. Preflight starts no job;
  submission uses a fresh UUIDv4 (`X-WGSE-Job-ID`) and records `rerun_of`. After
  an uncertain response, look up that ID before explicitly resending it. If
  the resend is refused, changing folders still uses the same ID, so a late
  original attempt cannot create two jobs.

- **Queries and jobs.** Quick queries (`inspect`, `microarray/identify`, `library/facts/show`,
  `ref/status`, `ref/list`) start at once. Analysis jobs and dedicated
  downloads have independent limits (`--max-jobs`, default 1, and
  `--max-downloads`, default 3). The job response and both job listings mark
  dedicated downloads with `"lane": "download"`. These include explicit catalog
  installs (`ref/get`, `data/get`, `library/examples/get`) and
  dedicated resource fetches (for example `data/get` with `download: true`).
  Local indexing, imports, deletion and analysis that may fetch prerequisites
  stay in the analysis lane. An install can still verify and prepare its own
  download locally. Jobs that save to the same folder run one after another
  across both lanes because commands use fixed file names there. `ref/index`,
  `ref/check` saves beside its FASTA; given a library folder
  they also hold its `genomes` folder. Library installers hold both folders.
- **Resuming downloads.** `POST /v1/jobs/{id}/rerun?resume=1` requests
  a new attempt for a cancelled, failed or interrupted download. A supported
  public download returns a consent disclosure, not a running job. After
  approval, use the JSON exchange below to start it. The route never accepts
  a source URL from the caller. The installer uses its existing partial only
  when it matches the source URL and integrity checks; when it cannot resume,
  it starts again. The current server network mode applies; neither the old
  job's network mode nor its bulk-transfer approval is reused.
  A forced example download can leave some previous files untouched; restart it
  with `force` rather than resuming it here. Aspera does not report live byte
  counts or ETA, and older Aspera partials with no source record restart once
  rather than reusing bytes from an unknown URL.
- **Guarded download plan.** HTTP discovery and `--ready-json` advertise
  `guarded_job_rerun`. `GET /v1/jobs/{id}/rerun` returns `kind: "offline"` or a
  public-download plan (`origins`, `files`, `folders`, and a `plan` ID).
  For an offline retry or a download resume that would verify an online-only
  reference file, GET can instead return 409 `file_online_only` or
  `reference_unconfirmed` with the file approval disclosure. Send
  `allow_online_only=1` and the disclosed `online_only_digest` to recheck the
  review. This is separate from consent for the public download plan; a
  subsequent POST must confirm both when both apply.
  Plans are available for previously started, unfinished catalog reference
  installs and HTTP example downloads, not forced replacements or Aspera
  transfers. To request download-resume approval, POST `resume=1` with an
  empty body (or `{"resume": true}` without query parameters). In Low or Full
  mode, the server returns 409 `job_network_consent_required` with `consent`:
  `mode`, `origins`, `files`, `folders`, `downloadBytes`, optional `licences`,
  and a single-use `approval` ticket. Disclose those details and obtain fresh
  consent before POSTing `{"resume": true, "approval": "<ticket>"}` without
  query parameters. Off mode returns 403 `job_network_blocked` with no ticket.
  The ticket is bound to the job, workspace, plan, review choice and current
  network mode; an expired, consumed or changed approval requires another
  review. The daemon supplies the approved plan and transfer options to the
  worker, including bulk-transfer approval in Low mode, and restricts public
  reads to the disclosed origins, including redirects. A GET plan ID alone
  does not authorize a transfer.
  For failed or interrupted Polygenic scores or Ancestry analyses, use
  `GET /v1/jobs/{id}/rerun?download=1` to inspect possible catalog and reference
  downloads, then POST `review=1` to request a consent ticket. After fresh
  consent, POST `{"resume": false, "review": true, "approval": "<ticket>"}`.
  This starts the saved analysis again; it does not promise to resume partial
  downloads. Other analyses may require installing reference data separately.
  When online-only file approval also applies, include `allowOnlineOnly` and
  `onlineOnlyDigest` in the final JSON request; download consent does not
  replace that separate approval.
- **Isolation.** Each job runs the API function in its own worker process.
  A crash or a cancel affects only that job. Its log, at the CLI's log level
  (`--debug` for more), is `<state>/server/jobs/<id>.log`. A worker gets its
  job only once the job is recorded as running. If the worker can't be
  started, recorded or given its job (a full disk, say), the job fails with
  the reason in its `error`, the worker is stopped and the slot freed.
- **Command receipts.** The worker records a CLI invocation from the typed
  arguments it received. `invocation.argv` is the argument vector, and
  `invocation.command` quotes it for `invocation.shell` (POSIX shell or
  PowerShell 7). This is the equivalent `wgsextract` command, not the internal
  Python worker process. Running it in a terminal uses your CLI configuration
  and permissions, not the server's folder scope. The optional field is not
  sent in job listings, remote reads, or the LAN review preview. Older jobs
  and operations without reproducible public CLI arguments do not have it.
- **Cancelling.** A queued job is cancelled immediately. A running job gets
  the API's `CancelToken`: tools stop, including running containers, and the
  manifest is written with status `cancelled` (exit code 130). If the job is
  still running 30 seconds later, it is killed. As on the CLI, partial
  outputs are kept unless the `atomic_outputs` setting is on. `reads align` is an
  always-atomic exception: its failed or cancelled validation/writes preserve
  previous completed outputs.
- **Persistence.** Job records are kept in `<state>/server/jobs/<id>.json`,
  so a restarted server still lists the earlier jobs and their results. A
  finished job whose record can't be saved yet stays listed and is saved
  once the disk recovers, when another job finishes. Jobs that were queued
  or running when a server stopped are marked `interrupted`. Start them
  again with `rerun`; commands with step-level resume
  ([step-resume.md](step-resume.md)) continue from their last finished
  step. One HTTP server uses a state folder at a time; a second one refuses
  to start.

For new `ancestry/admixture` results, `result.details.reference_populations` maps
each reported `ancestry_k7_*` or `ancestry_k12_*` component metric to the
ordered names of the top populations recorded by that run's reference
panel. These names describe the reference component, not the sample or
its relatives. Older results may omit this field.

### Verify a conversion before removing its source

Conversion never removes its input. Submit `POST /v1/ops/bam/verify-conversion`
with `{"conversion_job_id":"<id>"}` after a supported conversion job
succeeds. The server uses its own job records, not paths or a manifest
supplied by the client. A conversion and its verification must run in the
same server session. CLI conversions and jobs from a prior server session
have no usable receipt. For eligible whole-file conversions, the conversion
receipt records each source's identity before running and each output and index
identity afterward: absolute path, byte size, nanosecond mtime, filesystem
identity (including the Windows file change time when available) and a sampled
`wgse-fp1` content fingerprint (at most 3 MiB read per file, avoiding redundant
full-file hashing during conversion). Ineligible conversions record stat
metadata only. Files must be regular files at direct paths in allowed folders,
not symlinks. Verification reads the source and replacement back once, refuses
any change, and computes and records whole-file `sha256` digests for the
verified source, replacement and index in `result.details.verification`.

The verification job reports `result.details.verification`:

| Conversion | What the server verifies | Can remove source? |
| --- | --- | --- |
| Whole BAM → CRAM or CRAM → BAM (`reads/convert` with `to="cram"` or `to="bam"`) | Both files pass `samtools quickcheck`. Their ordered sequence dictionaries, coordinate sort metadata and read groups (including sample names) agree. Both headers must carry matching contig MD5s (`M5`) verified against the actual local FASTA. The full ordered decoded alignment records must agree, including flags, names, coordinates, CIGARs, bases, qualities and typed tags. Auxiliary tag order, program history (`@PG`), reference URI and the derived BAM bin are not compared. The converted index must byte-match a fresh sambamba or samtools rebuild and have no competing sidecar. | Yes, only if all checks pass. |
| `reads/convert` with `to="fastq"` (FASTQ export) | Checks file identity, not equivalence: FASTQ cannot retain coordinates, all alignment records, or read groups. | No |
| `reads/convert` with `to="ubam"` | Checks file identity only. uBAM discards mapped positions when the input is aligned; FASTQ lines also have fields a uBAM need not retain. | No |
| `reads/subset`, or conversion restricted to a region or gene | Checks file identity only. A subset never qualifies, even if it happens to contain every record. | No |

An equivalent job reports `status: "equivalent"`, `removable: true`, the
source, output and index identities, and `records` and `flag_counts` (counts
by exact decimal SAM flag). A deliberately lossy operation reports
`status: "not_equivalent"` and `removable: false`. Failed checks leave
`removable: false` and fail the job. No job ID for a failed or ineligible
verification can authorize removal.

Server BAM → CRAM conversions store existing `MD` and `NM` tags, and compare
the stored tags without asking the CRAM reader to fill in missing tags.
CRAM → BAM compares against the same decoded records the conversion reads,
including any `MD` or `NM` tags synthesized from the reference. A BAM with
no original contig MD5s cannot prove it used the FASTA that now encodes the
CRAM, even if its sequence names and lengths match, so keep that BAM.

Only present removal after successful verification, and confirm the exact
source path with the user first. `GET /v1/ops/bam/remove-source` reports
`destructive_allowed` for the current server session; a client should only
offer the move when it is `true`. This is not authorization for a later
request: the server checks its opt-in and the receipt again on submission.
Then send
`POST /v1/ops/bam/remove-source` with
`{"verification_job_id":"<verification job ID>","confirmed":true}`.
The server must have been started with `--allow-destructive`. It refuses the
operation if any job is being submitted, queued or running, and admits no other
jobs until the move is complete. This also covers other HTTP and MCP servers
using this version of WGS Extract under the same local account and user
state folder. It rechecks the verified source, replacement,
output index and local decoding reference files against the receipt;
changed, missing or unverifiable files leave the source in place.
The generic job `rerun` endpoint cannot repeat source removal.

Removal moves only the original alignment into a private `.wgse-removed-*`
folder beside it on the same filesystem; it does not permanently erase it
or reclaim its space. Original indexes and other sidecars stay where they
are. `result.details.removal.recovery_path` gives the path to move back if
needed. WGS Extract never purges that folder. Cancellation is honored up to
the move; once it starts, the job reports the outcome of the move. If the
process is forcibly stopped, check the last progress message and the recovery
folder before retrying. Avoid other programs writing to
the files during verification or removal. If an external change is detected
while moving the source, the job reports a failure and preserves the moved
file in the recovery folder, even when it cannot restore the original name.

### Job history retention

The HTTP server checks history at startup and after jobs finish. It keeps
at least the 100 most recently finished jobs with their logs, even if they
exceed the 64 MiB storage target. When above the target, it works oldest
first outside that minimum:

- Keep records for published outputs (including completed files from failed
  batches and written result cards), Library lineage and guided results,
  conversion and recovery receipts, linked reruns, analysis batch members,
  and failed or cancelled downloads that can be resumed.
  Only their worker logs can be removed; a retained job with no log returns
  an empty log response.
- Remove other old records and their logs, including jobs that only return
  a status or query results. Their job URLs then return `404`.
- Never prune queued, running or interrupted jobs. The server does not
  follow result paths or remove output files, manifests, Library entries
  or working copies.

`GET /v1/job-history` counts saved jobs (including interrupted jobs) and
the logical file sizes of their records, worker logs and the SQLite summary
index. It excludes active jobs and their growing logs, caches and user
outputs. This is a soft budget: history may remain over it if only protected
data remains. Changes to `config.toml` apply at the next server start.
To remove finished history entries explicitly on loopback, send
`DELETE /v1/job-history/{id}` or `POST /v1/job-history/remove` with
`{"ids": [...]}` or `{"all_finished": true}`. Both refuse active (`queued` or
`running`) jobs on explicit IDs (`409 job_active`), are disabled on
non-loopback listeners (`403 job_history_local_only`), and never delete output
files on disk.
MCP has separate, temporary session history and does not use this policy.

### Working copies

With the local HTTP server running, `GET /v1/working-copies` lists verified
SSD copies whose original sources are inside allowed folders. It returns the
configured `mode`, `idle_hours`, `max_size_gib`, and `copies`: each copy's `id`,
original `source`, `bytes`, `last_used` (Unix seconds), and `in_use` status.
`DELETE /v1/working-copies/{id}` removes only the idle cached data, never the source.
It returns `409 working_copy_busy` when a job holds a copy and `404` for
missing or out-of-scope copies. Both routes require the usual bearer token
and are disabled on non-loopback listeners.

Jobs can emit `working_copy` progress events while staging or reusing a copy.
Once a copy is ready, the event's `working_copy` reports `bytes` across the
distinct copies used so far and the job's `idle_hours` limit. `GET /v1/jobs/{id}`
retains this summary after later progress events and after the job finishes.
It contains no source or cache paths.
The server checks for expired entries once a minute. Explicit working-copy
flags on `serve` apply to its jobs and cache management. Manage policy in the
`[storage]` table of the [configuration reference](https://wgse.bio/wgsextract-cli/configuration.html).

### Remote HTTP access

You choose the listening interface. The HTTP/JSON listener accepts numeric IPv4
or IPv6 addresses without forward or reverse DNS resolution. `--listen` overrides
`server.listen`. An explicit `--port` overrides any port embedded in either
listen value. Without `--port`, an embedded listen port overrides `server_port`.
Use `[::1]:8080` for IPv6 with a port. MCP listeners remain loopback-only.

For a remote connection, configure the HTTP server before starting it:

```toml
[server]
listen = "0.0.0.0:8080"
public_url = "https://genomes.example"
allowed_hosts = ["genomes.example:8080", "genomes.example"]
allowed_origins = ["https://app.example"]
viewer_files = true
```

Non-loopback binds require a nonempty bearer token, an explicit Host list and
`server.public_url` (or `--public-url`). Set this advertised origin to the
connectable URL clients should use, including HTTPS and the external port when
you have a TLS proxy. Its canonical authority must appear in `allowed_hosts`.
It cannot be a wildcard bind address. The setting publishes an address; it does
not configure TLS or expand the request Host allowlist. Discovery, ready JSON,
curl hints and OpenAPI use this public URL; `bind_url` in non-loopback discovery
and the startup warning identify the actual listening interface separately.
The public URL option is for non-loopback listeners only. A loopback bind with
a saved public URL refuses to start rather than advertise an authority its
strict Host policy would reject. An explicit loopback `--listen` selects local
mode and ignores the saved public URL unless you also pass `--public-url`.
The bundled desktop server pins `--listen 127.0.0.1 --port 0`; its client accepts
only numeric loopback ready URLs and refuses redirects before sending tokens
or sample parameters. The separately configured remote viewer is an explicit
opt-in and does not change ordinary job destinations.

The CLI generates a fresh token at startup; give it to the remote client through
a private channel. Remote health requests also require it. The startup warning
names the interface and exposed API: anyone with this token can start jobs,
cancel them, read logs and lookups, and read viewer files when enabled.
Existing destructive-operation and path guards still apply.

Use HTTPS outside a trusted encrypted tunnel. The built-in listener speaks
HTTP, not TLS: you provide a TLS reverse proxy and its certificate, including
certificate renewal. For example, keep `listen = "127.0.0.1:8080"` behind a
loopback proxy, or bind a private backend interface and firewall it so only your
proxy can reach it. A loopback backend retains strict loopback Host/Origin checks;
configure the proxy to send the backend's exact loopback Host and omit Origin
for backend-to-backend requests. For a non-loopback backend, preserve an
authority in `allowed_hosts`. Neither mode trusts `Forwarded` or
`X-Forwarded-*` to expand its allowlist. Install your operator-provided
certificate on the proxy; the CLI does not fetch certificates or configure it.
Plaintext HTTP exposes tokens and genomic bytes to anyone who can observe
traffic. Limit network access and proxy logs, especially query strings containing
genome paths, to your intended clients.

Non-loopback listeners accept only exact `allowed_hosts` entries and configured
`allowed_origins` when a request includes Origin. List scheme, hostname and port
(if present) for each origin; no wildcard, userinfo, path or trailing slash.
Native backend clients can omit Origin. A loopback listener keeps its existing
same-origin checks for the job API regardless of these lists.

**Viewer files are off by default.** Enable them with `server.viewer_files`.
Clients send a bearer token in a header, not a URL or cookie. You allow file
paths through `server.guard.roots`: the same canonical roots established by
`--allow`, `server_allowed_paths` and existing configured libraries.
The endpoint rejects `..`, network/device paths, symlink escapes, directories
and other non-regular files. It provides no directory listing.

On Windows, use an absolute path under a canonical allowed root on a local
drive. UNC paths and mapped network drives are not supported. The server opens
each component relative to a pinned directory handle and refuses symlinks,
junctions and other reparse points along the path, even if they point inside
an allowed root. Use the file's direct local path instead. The viewer also
refuses files with an open writer on Windows, where writes can become visible
before the file timestamp changes.

On Unix, the server pins the canonical path with directory-relative, no-follow
opens. On platforms without a safe open method, file serving fails closed with
503 `viewer_unavailable`; the job API remains available.
The path guard is not a sandbox against other programs running as you.

Send `Range: bytes=START-END` for a closed byte range. Each closed-range GET
can return up to 64 MiB. Whole-file, suffix and open-ended GETs can return up to
32 MiB. An invalid, multipart, unsatisfiable or oversized range returns 416
with `Content-Range: bytes */SIZE`. `HEAD` returns metadata without the GET
size caps; without a range, it reports the full file size.
Range responses include an `ETag` so clients can reject a multi-request read
if the file changes between requests.
Update the desktop app along with the server if you need larger ranges. The
current app requests those in smaller pieces; older apps may show a read
error for a range larger than 64 MiB.
Read/seek failures and detected in-place file changes after response headers
abort the connection rather than adding an error to the genomic bytes.
Clients must reject an incomplete body. For browser requests, only an exact
configured app origin receives CORS access, including preflight for
`Authorization` and `Range`. The endpoint sends
no wildcard CORS or credential/cookie permission. Keep the general API token in
your trusted client backend; do not give it to a genome viewer page.

## MCP

`wgsextract serve --mcp` speaks MCP over stdin and stdout: one JSON-RPC
message per line, protocol versions 2024-11-05 to 2025-11-25. It needs no
extra packages. Logs go to stderr. Configure your client to start it, for
example:

```json
{
  "mcpServers": {
    "wgsextract": {
      "command": "wgsextract",
      "args": ["serve", "--mcp", "--allow", "/home/<user>/wgs"]
    }
  }
}
```

Tools are named after the operations, with `_` between words: `info`,
`microarray_identify`, `lookup_variant`, `library_facts_show`, and with `--allow-jobs` also `call_small`,
`lineage_mt` and the others. Each tool's input schema is its
Params' JSON Schema. These tools are always offered:

- `read_manifest`, `query_variants` and `report_section`: the
  [lookups](#lookups).
- `list_jobs`: list the jobs.
- `job_status`: a job's status and result. `wait_seconds` waits for the job
  to finish.

With `--allow-jobs`, `cancel_job` is offered too. Each MCP session has its
own jobs, so several agents can run servers at once. When the client
disconnects, its running jobs are cancelled and the session's job records
are removed; outputs and their manifests stay where the jobs saved them.
A line over 1 MiB closes the stdio session after an error. Stdio accepts up
to 16 concurrent tool calls; if all slots are in use, excess calls receive
JSON-RPC error `-32000` while control messages remain available.

- **Query tools** wait for the result. They send `notifications/progress`
  when the client gives a `progressToken`, and are cancelled by
  `notifications/cancelled`.
- **Job tools** return the started job at once. Follow it with
  `job_status`.

Results are the job record, as `structuredContent` and as compact JSON
text. A failed analysis or a refused path is a result with `isError: true`
that says why, so the agent can correct itself.

### MCP over streamable HTTP

`wgsextract serve --mcp-transport http` serves the same tools over MCP's
streamable HTTP transport, for clients that connect to a running server
rather than start one. It needs the optional `mcp` package, the official
MCP Python SDK: `pip install 'wgsextract-cli[mcp]'`, or `pixi run -e mcp`
from a source checkout (the `dev` environment has it too). Without it, the
command stops and says so; stdio needs nothing extra.

```console
$ wgsextract serve --mcp-transport http --allow ~/wgs
WGS Extract MCP server (streamable HTTP) on http://127.0.0.1:41874/mcp (read-only queries)
Token: 9fJw2...
  (also in ~/.../state/server/mcp.json, readable by you only)
Allowed folders: /home/<user>/wgs
```

Point your client at the URL and send the token as a bearer token, for
example:

```json
{
  "mcpServers": {
    "wgsextract": {
      "type": "http",
      "url": "http://127.0.0.1:41874/mcp",
      "headers": { "Authorization": "Bearer 9fJw2..." }
    }
  }
}
```

The token and port are new each launch unless you fix the port with
`--port` or `server_mcp_port`; a client can read both from `mcp.json`. The
server is guarded like the HTTP API: it listens on 127.0.0.1 only, refuses
requests without the token (401 `unauthorized`) or with a foreign `Host`
or `Origin` (403 `bad_host`, `bad_origin`). Duplicate `Host`, `Origin` or
`Authorization` headers are refused. Requests have a 1 MiB body limit;
the transport limits concurrency to 32, closes idle keep-alives after
five seconds and closes incomplete requests after ten seconds. The tools,
`--allow-jobs`, `--allow-destructive` and the path guard
are the same as on stdio.

Unlike stdio, every client of one server shares its job list: anyone with
the token sees and, with `--allow-jobs`, can cancel all of its jobs. A query
whose call is cancelled, or whose client disconnects, cancels its job.
Started jobs run until they finish or the server stops, which cancels the
running ones and removes the job records, as on stdio.

## Settings and options

| Setting | Option | Default |
| --- | --- | --- |
| `server_port` | `--port` | 0: any free port |
| `server.listen` | `--listen ADDRESS[:PORT]` (HTTP/JSON loopback only) | 127.0.0.1 |
| `server.max_connections` | | 32 |
| `server.header_timeout_seconds` | | 10 seconds, headers and keep-alive idle only |
| `server.allow_reference_removal` | | `false`; opt in to catalog reference removal on loopback HTTP |
| `server.allow_removals` | `--allow-destructive` (passed by the desktop app) | `false`; desktop-app opt-in to start its loopback CLI server with `--allow-destructive` (not read by `wgsextract serve` directly) |
| `server.allowed_hosts` | | none; required for non-loopback |
| `server.allowed_origins` | | none; exact app-origin CORS for viewer files |
| `server.viewer_files` | | false |
| `server_allowed_paths` | `--allow DIR` (adds) | none, plus the library and output folders |
| `server_max_jobs` | `--max-jobs` | 1 |
| `server_max_downloads` | `--max-downloads` | 3 |
| `server_job_history_min_jobs` | `--job-history-min-jobs COUNT` | 100 |
| `server_job_history_max_bytes` | `--job-history-max-bytes BYTES` | 67108864 (64 MiB, soft limit) |
| `server_mcp_transport` | `--mcp-transport http` (implies `--mcp`) | http |
| `server_mcp_port` | `--port`, for MCP over HTTP | 0: any free port |
| | `--allow-destructive` | off: requests that delete data are refused |
| | `--ready-json` | off: the address is only printed to stderr and saved |

`wgsextract serve` always launches the native `wgsextractd` daemon (discovered
via the active Python environment, `PATH`, or a built `daemon/` binary in a
source checkout).

Workers use the same config.toml as the server (`--config`). A request
parameter that is left out takes its setting, as on the CLI.

In the Next desktop app, Settings writes additional folders to
`server_allowed_paths`, the analysis job limit to `server_max_jobs`, and the
local-only removal opt-in to `server.allow_removals` in the users workspace's
`config.toml`. Restart the desktop app to apply these changes to an existing
listener; until then, it keeps its previous permissions and limit. Removing an
additional folder does not revoke access provided by a built-in root or a
different allowed parent, and never deletes the folder or its files.

A program that starts the server itself, such as a desktop app, passes
`--ready-json`. Once the server listens, it prints
`{"url": ..., "token": ..., "pid": ...}` as one JSON line on stdout, so the
program needn't parse the banner or find the state folder. It works for the
HTTP API and MCP over HTTP, not MCP over stdio, and not with `--json`.
If the server can't start, for example because another server holds the
state folder, it prints `{"error": {"message": ...}}` instead and exits.
Such a program should also pass the global `--parent-pid` with its own
process ID (`wgsextract --parent-pid PID serve ...`), so the server exits
when the program dies, even when it is killed.
