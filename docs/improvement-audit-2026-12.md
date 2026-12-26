# Improvement audit, December 2026

A read-only audit of the whole repository on 2026-12-16, covering
performance, engineering, correctness, functionality, docs and process. It
lists suggestions with evidence so that an agent can pick one up without
repeating the investigation. Nothing here has been changed in code yet.

## How to use this report

- **This is research, not a queue.** The open issues are still the work
  queue. An owner turns a finding into work by filing or endorsing an issue
  that cites its ID (for example `CLI-2`). Don't start a finding that has no
  issue.
- **Check the evidence first.** Four of the five reviews read commit
  `75aa5c97b`; the product review was re-checked on `61494e8ae` (batch #31,
  the v0.16.0 command reorganisation). Line numbers drift, so open the cited
  file and confirm the claim before changing anything.
- **Confidence labels.** *Verified* means a second pass re-read the code or
  re-ran the command. *Read* means one reviewer confirmed it by reading or
  measuring. *Suspected* means reasoning that nobody has run. Treat
  *suspected* items as a question to answer with a small test first.
- **Effort** is S (hours), M (a day or two) or L (more).
- **Owner approval.** Items marked *owner decision* touch consent, network
  defaults, licences, security or product direction. They wait for an owner,
  as the supervisor rules require.
- **Bugs need red and green.** Every correctness item needs a regression
  test that fails on the parent commit.
- **When a finding lands or is rejected,** edit its line here: add the issue
  or PR number, or a one-line reason for declining it.

Timings were taken on a busy 8-core workstation. Ratios held across
repeats; absolute numbers are noisy.

## Suggested order

The [state of the art section](#state-of-the-art-and-best-practice) sharpens
several findings and adds `SOTA-` items. Read a finding's entry there before
starting it. `SOTA-1` (htslib security release) and `SOTA-2` (GLIMPSE2
output fixes) belong near the top of this order once an owner approves them.

1. `CLI-1` (config shadowing), because it silently changes every run on an
   affected machine.
2. The wrong-result risks: `CLI-3`, `CLI-4`, `CLI-5`, `CLI-9`, `CLI-10`.
3. `PROD-1` (renamed commands give no pointer), now that the reorganisation
   has shipped.
4. `CI-1` (confirm the routing step time on one hosted run), then `CI-5` and
   `GUI-9` (bound hung tests).
5. Cheap wins: `SRV-1`, `CLI-8`, `GUI-1`, `PROD-5`, `PROD-6`, `CI-10`,
   `CI-11`, `CI-12`.
6. The larger pieces: `GUI-2`, `CI-2`, `SRV-2`, `SRV-9`.

## CLI core (`src/wgsextract_cli/`, excluding `server/`)

Paths in this section are relative to `src/wgsextract_cli/`.

### CLI-1. A legacy config file replaces the workspace config, and `ref bootstrap --ref` writes one

Correctness, S, verified.

- `core/config.py:270-279`: `default_config_path()` returns a legacy file
  whenever one exists. `load_config()` (`:314-334`) only logs a warning, in
  Python's default log format, on every command. Nothing is layered.
- `commands/ref/library_commands.py:697-712`: `run_bootstrap` calls
  `save_config({"reference_library": ...})` when the setting is empty, so a
  per-run `--ref` flag becomes a persistent setting. A test or agent run
  with an un-isolated home directory then leaves a one-line config that
  hides the real one.
- Change: persist only behind an explicit flag. Layer the legacy file under
  the workspace file, or refuse to run when both exist. Add a test guard
  that fails when a test writes to the real user config directory.

### CLI-2. Any non-empty config loads the whole policy package on every invocation

Performance, M, read (measured).

- `core/settings_schema.py:25-27` runs `load_default_policy()` at import;
  `core/config.py:361-372` imports that module whenever the config has
  content. That reads 8 JSON files and builds about 94 dataclasses.
- `--version` took 212 ms with a one-line config and 79 ms with an empty
  one.
- Change: resolve policy-derived choices lazily in the fields that need
  them, or validate against a small static table.

### CLI-3. Allele annotators skip left-alignment and build checks when no FASTA resolves

Correctness, S, read.

- `75aa5c97b:commands/vcf/annotation_helpers.py:367-386`: `normalized_inputs(...)`
  runs only under `if reference:`.
- ClinVar requires a FASTA (`commands/annotate/clinvar_revel.py:82-85`).
  REVEL, CADD, gnomAD, SpliceAI, AlphaMissense and PharmGKB pass
  `lib.fasta`, which may be `None`.
- `75aa5c97b:commands/vcf/matching.py:734-737` returns early for tables without
  REF/ALT, so a user PhyloP table gets no build check.
- Change: require a FASTA as ClinVar does, or compare the query and resource
  header builds and warn in the result. Not yet known: how often `lib.fasta`
  is `None` in practice.

### CLI-4. An input with no recognisable build inherits the library's guess

Correctness, S for the commands and M for the resolver, verified for
`lineage y`.

- `commands/_lineage/ydna.py:203-207`: the build comes from `--build`, the
  VCF or `lib.build`. The BAM header, which `info` already reads, is not
  consulted, and `_yleaf_build` (`:114`) defaults to hg38 with only a
  warning. The mismatch guard at `:220` runs for VCF and CRAM input only.
- `commands/_lineage/ystr.py:104-106` ranks the header's own chrY length
  last.
- `core/ref_library/resolver.py:811-821`: `confirmed_build` falls through to
  the FASTA index build, where the FASTA may itself be a default. A reviewer
  reproduced a Y-only hg19 header resolving to hg38 against a library with
  only an hg38 index.
- Change: take the build from the input header first in both commands, and
  refuse when it is unknown. Not yet run: whether Yleaf then gives a wrong
  haplogroup or a no-call.

### CLI-5. `--build` is trusted without a header check in some commands

Correctness and duplication, S, read.

- Unchecked: `commands/ancestry/admixture.py:256` and `:443`,
  `commands/_lineage/ydna.py:203`, `commands/_lineage/ystr.py:105`.
- Checked in sibling commands: `commands/ancestry/roh.py:133-140`,
  `commands/_lineage/yprivate.py:134-146`,
  `core/raw/cfasta_ancestry.py:60-64`.
- The chrY-length-to-build table exists three times with different conflict
  rules: `commands/_extract_poz.py:11`, `ydna/ystr/analysis.py:25`,
  `core/mygenomes/facts.py:36`.
- Change: one `resolve_build(override, lengths)` in `core/builds.py` that
  raises on contradiction, used at every site.

### CLI-6. A genome whose indexing was interrupted is downloaded again in full

Performance, S, read by one reviewer only.

- `core/ref_library/processing.py:343` downloads whenever status is not
  `"installed"`. `core/ref_library/catalog.py:277-281` reports `"unindexed"`
  for a FASTA without an index, and the download is published before
  recompression and indexing run.
- Change: for `unindexed`, go straight to `process_reference_file` when the
  file matches the catalogue checksum or is already BGZF.

### CLI-7. Each annotator makes 6 to 9 single-threaded passes over the query

Performance, M, read (not timed).

- `75aa5c97b:commands/vcf/matching.py:219-239`: a per-record Python rewrite to an
  uncompressed file, then three separate compressed files (split,
  left-align, sort).
- `75aa5c97b:commands/vcf/annotation_helpers.py:387-395` splits the already-split
  query again.
- `75aa5c97b:commands/vcf/matching.py:169-186` tags every untagged record, including
  gVCF reference blocks that the annotate step excludes.
- `commands/annotate/chain.py:561-590` runs each annotator as a child, so
  only the resource side is cached.
- Change: pipe split, left-align and sort uncompressed; drop the second
  split; skip tagging reference blocks; normalise once per chain.

### CLI-8. Outside an activated Pixi environment, every tool call goes through `pixi run`

Performance, S to M, read (measured).

- `core/pixi_tools.py:746-757` probes `sys.prefix` only when
  `PIXI_ENVIRONMENT_NAME` is set. Calling the environment's Python directly,
  as agents and the `api` package do, takes the slow path.
- `info` on a 190 KB BAM took 4.8 s, against 0.8 s with the variable set.
- Change: treat a `sys.prefix` that contains `conda-meta/pixi` as the
  current environment. Tools that depend on activation scripts (the JVM
  ones) need the prefix `bin` on the child `PATH`.
- Related: the version-probe cache in `core/dependencies.py:116` lasts one
  process, so `tools check` re-probes 56 tools each run (7.2 s). Persist it
  by the fingerprint already computed at
  `core/dependency_checks.py:224-233`.

### CLI-9. Pseudoautosomal boundaries are defined in six places

Correctness, S to M, read. The template bug needs its own regression test.

- Tables: `core/sample_ploidy.py:296`, `core/microarray/raw_parse.py:68`,
  `core/raw/cfasta_info.py:77`, `core/microarray/templates.py:88`,
  `core/sex_inference.py:16`, `core/ref_library/processing.py:106`.
- Reported bug: `core/microarray/templates.py:936-942` passes the template's
  own-build position to `_haploid_letter`, which tests it against GRCh37
  boundaries. The 23andMe V2 template is NCBI36, so four PAR2 markers in a
  male sample are written as one letter. The call site was re-read; the
  boundary mismatch was not.
- `core/microarray/raw_parse.py:146` treats an unknown build as hg19.
- The GRCh38 ploidy template is two bases off the other tables. Its
  docstring says it mirrors bcftools, so that may be deliberate.
- Change: one table imported everywhere, and "unclassified" for an unknown
  build.

### CLI-10. `lineage mt` treats "matches neither reference" like "matches both"

Correctness, S, verified.

- `commands/lineage.py:734-738` has only the `if rcrs != chm13:` branch, so
  a VCF whose REF alleles match neither rCRS nor CHM13 keeps whatever origin
  its header claimed.
- Change: refuse, or name the first disagreeing position, when both are
  false.

### CLI-11. `reads sort` decodes single-threaded and several writers index in a second pass

Performance, S per site, read (not timed).

- `commands/reads/files.py:266-267`: the `samtools view` stage has no thread option;
  `:285` and `:313-314` index afterwards.
- `commands/reads/files.py:638-643`: with sambamba installed, `to-bam` views then
  indexes; the other branch already writes the index while it writes.
- Same pattern: `commands/alignment/gpu.py:197-216`,
  `commands/alignment/backends.py:300-318`,
  `core/alignment/cram_staging.py:322-329`.

### CLI-12. A few outputs are rewritten in place

Correctness, S each, read.

- `commands/alignment/output.py:276-281`: reheader, replace and index on an
  already-published BAM. A kill in between leaves a new BAM beside the old
  index.
- `core/ref_library/processing.py:777-785`: ploidy files are opened for
  writing at the final path, and an empty file counts as installed.
- `core/settings_schema.py:262`: `atomic_outputs` defaults to off, so 33
  `safe_output` call sites write to the final path. This is documented and
  deliberate. Flipping the default is an *owner decision*.

### CLI-13. A trust-on-first-use FASTA is hashed on every `ReferenceLibrary` construction

Performance, S, read (not timed).

- `core/ref_library/resolver.py:590-591` calls `verify_fasta()`;
  `core/ref_library/download_manifest.py:200-214` hashes with no cache.
  Affects genomes added with `ref download --url`.
- Change: memoise on path, device, inode, size and mtime.

### CLI-14. Nine hand-rolled `samtools idxstats` call sites

Engineering and performance, M, read.

- Sites include `core/alignment/metrics.py:629`, `core/output_checks.py:58`,
  `core/chunked_alignment.py:110`, `core/warnings.py:99`,
  `core/variant_files.py:718`, `core/y_contigs.py:223`,
  `commands/call/contig_calling.py:91`. Only `core/warnings.py` uses the
  CRAM container-header shortcut and the thread cap.
- `core/chunked_alignment.py:110-116` reads a whole CRAM on every resume.
- Change: one helper, with the count cached in the chunk state file.

### CLI-15. Long-read chunked alignment encodes records twice

Performance, M, suspected.

- `core/alignment/_chunk_groups.py:65-80` writes group files in the output
  profile; `core/chunked_alignment.py:818-833` decodes and re-encodes them.
  `core/staged_alignment.py:408-423` writes a read-once checkpoint at
  compression level 6. minimap2 dominates these runs, so the gain is a
  guess.

### CLI: two unread leads

- `core/resource_mirrors.py:235` may publish without a whole-file hash when
  `verify` is `None`.
- `download_bootstrap` may lack a cross-process lock around archive
  extraction.

## Server helpers and Go daemon (`src/wgsextract_cli/server/`, `daemon/`)

The Go daemon is the only HTTP surface. `server/` is a set of
stdin/stdout helpers that it spawns. The GUI contract is the schema under
`src/wgsextract_cli/assets/schemas/`, generated from `server/transport.py`;
`contracts/` holds CLI output-contract baselines.

### SRV-1. The static operation catalogue is refetched from Python on every call

Performance, S, verified.

- `daemon/internal/mcp/server.go:1121` calls `ListOperations` on every MCP
  tool call; `mcp/server.go:631` and
  `daemon/internal/server/routes_ops_native.go:325` do the same.
- The response is 1.66 MB of JSON: 52 ms on a warm worker, about 1 s cold.
  Only `openapi` is cached in Go (`daemon/internal/jobs/preflight.go:1671`).
- Change: cache the operation list the same way, keyed on the resolved
  Python executable. Do the same for `capabilities`.

### SRV-2. Opening one library file revalidates the whole library under the scan lock

Performance, M, read (latency not measured).

- `daemon/internal/server/routes_next_files.go:569` calls
  `ResolveFileLocation` (`daemon/internal/library/scanner.go:878`), which
  takes the scan lock, parses `library.json` (`:977`) and stats every
  tracked file (`:1606`, `:2760`) on each view, download or range request.
- Change: resolve the ID from the cached locations and validate only that
  file's stamp; fall back to the full path on a miss.

### SRV-3. Whole-second timestamps still decide ordering

Correctness, S, read. Same class as the mtime fix in #2747.

- `daemon/internal/jobs/record.go:52`: the timestamp layout has no
  fractional seconds.
- Job listings sort by creation time and then by random ID
  (`daemon/internal/jobs/history.go:431`, `:455`, `:475`, `:1039`, `:1067`).
- The "latest result" picker does the same
  (`daemon/internal/server/routes_jobs_native.go:705`), as do
  `daemon/internal/jobs/coverage.go:187` and `daemon/internal/jobs/sex.go:120`.
- Change: use `FinishedNs` where present and add a nanosecond creation time
  or admission sequence.

### SRV-4. Snapshot coalescing ignores some enrichment options

Engineering, S, read. Latent today.

- `daemon/internal/library/scanner.go:112`: the in-flight key has coverage
  and lineage but no sex flag; the cache fast path (`:985`) checks coverage
  and sex but not lineage.
- Change: one enrichment bitmask used in both.

### SRV-5. Settings files are re-read on every viewer byte-range request

Performance, S to M, read (cost not measured).

- `daemon/internal/server/routes_viewer.go:1707` and `:497`; also
  `daemon/internal/server/server.go:1288` and `routes_remote.go:21` for
  remote sessions.
- Change: cache the parsed result keyed on the file's full stamp, so the
  fail-closed behaviour on a config change is kept.

### SRV-6. Warm Python workers are dropped after 60 seconds and never prewarmed

Performance, S, read (measured).

- `daemon/internal/jobs/preflight_pool.go:25`. A cold call costs about 1 s;
  a warm worker holds about 61 MB.
- Change: start one worker once the listener is up and keep one with a much
  longer idle time.

### SRV-7. Two Python launches bypass the hardened launcher

Hardening, S, read.

- `daemon/internal/server/routes_library_scan.go:412` and `:787` use a bare
  command, while the preflight path (`daemon/internal/jobs/preflight.go:2156`)
  scrubs the environment, sets a process group and terminates the tree.
- Change: route both through one shared launcher.

### SRV-8. Go response structs are hand-written against a schema generated from Python

Engineering, M, partly read.

- The schema has 88 definitions; about 9 are validated against live daemon
  responses in `tests/`. Nothing in `daemon/` references the schema.
- Change: a table-driven Go test that marshals one fixture per response
  struct and validates it against the checked-in schema.

### SRV-9. Two library scanners must stay byte-compatible

Engineering, L, read.

- Go `daemon/internal/library/scanner.go` (5,128 lines) and Python
  `server/library.py` `scan_library`, still used by
  `server/library_suggest.py:278` and scan import. Go reproduces Python's
  version hash exactly (`scanner.go:4557`).
- Change: have Go pass its snapshot to the Python helpers, then retire
  `scan_library`.

### SRV-10. Parity comments point at sources that no longer exist

Engineering, S, read.

- 234 "matching X in Python/TS" comments in non-test Go files name 25 Python
  files and several Node files that are gone.
- Change: sweep them; keep only those with a live counterpart and say which
  side is authoritative.

### SRV-11. The remote listener sets no idle or connection limits

Hardening, S, read. *Owner decision.*

- `daemon/internal/server/remote_listener.go:259` and
  `daemon/cmd/wgsextractd/main.go:632` set only `ReadHeaderTimeout`.
- Suggestion: set `IdleTimeout` and `MaxHeaderBytes` and cap connections.

### SRV-12. The router keeps two hand-maintained route lists

Engineering, S to M, read.

- The switch at `daemon/internal/server/server.go:1368` and
  `isKnownPostRoute` at `:1537`. No test references the second.
- Change: one route table drives dispatch and the 404/405 decision.

### SRV-13. Oversized Python helpers and repeated action names

Engineering, M, read.

- `server/plan_helper.py` (1,829 lines) has clean cuts at rerun (871-1112),
  public download (1113-1375), coverage (553-718) and analysis batch
  (752-870).
- `server/reference_checksum_paths.py` (1,504 lines) is one `if cmd ==`
  chain from line 1230.
- Action names are string literals in `plan_helper.py:1501`, in Go's
  requests and in `daemon/internal/jobs/preflight_pool.go:39`. An action
  missing from the Go list silently loses its retry.
- Review-round test filenames were replaced by behaviour/source names in #2840
  (for example, `remote_library_roots_etag_test.go`).

## Desktop app (`gui/`)

`gui/next` is the Svelte New UI. `gui/app` holds the Classic client, shared
TypeScript and the Tauri shell. Both are served by the Go daemon; the Node
backend that some docs describe no longer exists. Both UIs still take about
equal churn.

### GUI-1. Docs contradict the code on the default UI and the backend

Docs, S, verified. Fits the docs fast path.

- `daemon/internal/server/routes_assets.go:75-92`: the New UI is the default
  unless the saved setting is `classic`. `gui/next/ARCHITECTURE.md:7` and
  `gui/next/README.md:12` say Classic is.
- `gui/devdocs/architecture.md:12`, `gui/README.md:29`,
  `gui/next/README.md:41` and `gui/next/ARCHITECTURE.md:39` point at
  `gui/app/web/src/server/`, which is gone.

### GUI-2. The daemon's global job event stream has no client

Performance and engineering, M to L, verified.

- `daemon/internal/server/routes_jobs_native.go:149` and `:443` serve the
  stream; only one browser test requests it.
- The New UI tracks jobs five ways instead:
  `next/src/jobs/store.svelte.ts:216-232` (list poll plus up to three
  per-job streams), `next/src/library.ts:280-393` (`watchJob`),
  `tools/ToolRunStrip.svelte:81` (1.2 s loop), `tools/JobReceipt.svelte:41`
  (1.5 s loop) and `batch/run.svelte.ts:370-376` (750 ms loop).
- There are two event-stream parsers and two progress parsers.
- Change: the jobs store subscribes to the global stream once, and the other
  four read from the store. Keep the list poll for reconnect only.

### GUI-3. The live job log re-downloads its whole tail every 1.2 seconds

Performance, S to M, read.

- `next/src/jobs/JobLog.svelte:80-93`; `jobs/log.ts:1` keeps up to 256 KB
  and compares full strings. The daemon accepts `tail` and `max_bytes`
  (`routes_jobs_native.go:593-605`) but no offset.
- Change: add a byte-offset parameter and append on the client; back off
  when the text hasn't changed.

### GUI-4. Most polling loops ignore window visibility

Performance, S, read.

- Loops that keep running when hidden: `JobLog`, `ToolRunStrip`,
  `JobReceipt`, `watchJob`, `settings/RemoteAccess.svelte:107`, and the
  one-second clocks in `routes/library/JobProgress.svelte:40` and
  `ToolRunStrip.svelte:92`.
- Change: a shared `pollWhileVisible()` helper. `GUI-2` removes most of
  these.

### GUI-5. The whole English catalogue loads before first paint

Performance, M, read (size measured, paint cost not).

- `next/src/main.ts:3,13,27`; `next/scripts/locale-catalogues.mjs:39-52`
  includes 5,980 keys, 502 KB, emitted as an object literal (`:74`).
- Change: a core catalogue plus per-route catalogues loaded by
  `route-loaders.ts`, emitted as `JSON.parse`.

### GUI-6. Hard-coded English in the New UI, with no lint for it

Localization, S to M, read.

- Examples: `App.svelte:264`, `jobs/ResultFiles.svelte:56-58`,
  `routes/library/PersonAncestry.svelte:240,290`,
  `routes/library/PersonTasks.svelte:87,131,230`, `jobs/JobResult.svelte:377`,
  `tools/multi-sources.ts:41-98`, `tools/pgs-recipe.ts:25-34`,
  `jobs/StatesPage.svelte:26-74`.
- `jobs/api.ts:265` parses an English server sentence.
- Change: move them to the catalogue and add a rule to
  `gui/tools/localization/lint_next_locales.py` for literal text in markup.

### GUI-7. Six fetch wrappers and seven error classes

Engineering, M, read.

- The token header is attached by hand in `desktop-api.ts:16`,
  `jobs/api.ts:318`, `guided/operations.ts:28`, `references/api.ts:126`,
  `settings/api.ts:79` and `routes/learn/ExternalLink.svelte:78`. Only the
  jobs API handles an unauthorised response.
- Change: one `request()` on `desktopFetch` with one problem type, a default
  timeout and one unauthorised hook.

### GUI-8. Generated transport types are unused

Engineering, M, read.

- `gui/app/scripts/build-server-contracts.mjs` generates
  `app/shared/generated/server-transport.ts` on every build; nothing imports
  it. `next/src/jobs/api.ts:12-110` hand-writes the job types, with fields
  the generated type lacks, so the OpenAPI source is behind the daemon.
- Change: extend the OpenAPI to the fields the UI reads and import the
  generated types.

### GUI-9. Browser tests have no default per-test timeout

Engineering, S, verified.

- `gui/next/package.json:16`: `node --test` with no `--test-timeout`, which
  is unlimited by default. Classic has a 90 s per-test limit and a watchdog
  in `app/scripts/run-node-tests.mjs:19-22`. This is the pattern behind the
  host lock-up in #2011 (recursing browser test).
- Change: add `--test-timeout=120000` to the scripts and to
  `.github/workflows/gui-ci.yml:209`, or reuse the Classic runner.

### GUI-10. No retirement criteria for Classic

Engineering, L. *Owner decision.*

- The New UI is already the default, yet Classic received a new interleaving
  harness and 13 race fixes in batch #26.
- Suggestion: a parity checklist of what Classic still does that the New UI
  doesn't, then freeze Classic to security and data-loss fixes.

### GUI-11 to GUI-14. Smaller items

- **GUI-11.** Classic label tables exist in Go
  (`daemon/internal/server/classic_localization.go`) and TypeScript
  (`gui/app/shared/localization.ts`). Generate one from the other. M, not
  checked for drift.
- **GUI-12.** Two toolchains type-check the same shared files: TypeScript 7
  in `app`, 5.9 in `next`, with different strictness and two lockfiles.
  Consider one workspace and a shared base config. M.
- **GUI-13.** The jobs list poll always requests full detail
  (`jobs/api.ts:330`) and the handler sets no ETag
  (`routes_jobs_native.go:180-186`). Add an ETag or a `since` cursor and
  page the history. M, impact suspected.
- **GUI-14.** `tasks/TaskRoute.svelte:3-16` statically imports all guided
  flows, `routes/learn/LearnPage.svelte:35` loads all lessons eagerly and
  `App.svelte` imports four dialogs into the entry. Run a bundle report
  before spending effort. S to M, suspected.

## CI, tests and tooling

Known open work is not repeated here: #2606 (lazy command registry), #2297
(full suite 10 times faster), #2292 (halve runner-minutes), #1929
(consolidate CI), #2604 (certify batches once), #2294 (race tests) and #2290
(red-green proof).

### CI-1. The routing step may have become 5 to 10 times slower

CI cost, S to M. Local cost read; hosted regression suspected.

- A cold `select_tests()` costs 73.7 CPU-seconds locally. Saved job data
  from late November shows the hosted routing step at a 10 s median.
- `.github/workflows/pr_ci.yml:165` runs `scripts/ci_changes.py` with no
  disk cache; `scripts/ci_scan_cache.py:21` leaves the directory unset.
- First step: read the step time from one current `changes` job. Then set
  the cache directory, restore and save it with the cache action, and print
  route seconds to the step summary.

### CI-2. `ci_select_tests.py` grew from 743 to 5,147 lines in three days

Engineering, L, read.

- About 1,800 lines (roughly 1000-2850) check by AST that
  `tests/cli_helpers.py` and `tests/_vcf_cli_helpers.py` match an exact
  shape. `_scan_cli_groups_inner` (`:2857`) is one 990-line function.
- Suggestion: replace the static proof with a generated map of test file to
  command groups, plus a runtime guard that fails a test invoking an
  undeclared group. If the static approach stays, split along its seams:
  module scanner, lazy-export table, helper verifiers, group extraction,
  import graph, policy and OS routing.

### CI-3. A one-file leaf command change still selects 243 of 593 test files

CI cost, S for the tool, read.

- Single-file changes to eight leaf commands select 243 to 320 files; their
  intersection is 243.
- Change: add `--explain CHANGED TEST` that prints the edge path, and report
  the floor size and floor seconds from `scripts/ci_dependency_fanout.py`.

### CI-4. The documented pre-PR commands run the whole suite on one core

Developer experience, S, read.

- `pixi.toml:530` defines `test` as plain `pytest`; `just check` and
  `just ci` call it; `docs/developer_setup.md:194` recommends `just ci`.
  Serial runtime is roughly 85 to 95 minutes.
- Change: make `just check` run the diff-selected tests with
  `-n logical --dist loadgroup`, switch `test-ci` to `-n logical` and
  correct the doc line.

### CI-5. Nothing bounds a hung Python test except the job timeout

Test speed, S, verified.

- No `faulthandler_timeout` or per-test timeout in `pyproject.toml`,
  `pixi.toml` or `tests/conftest.py`. Job limits are 48 minutes.
- Change: add `faulthandler_timeout = 300` under pytest options. This dumps
  stacks but does not stop the test; add `pytest-timeout` as well.

### CI-6. The in-process caller fakes lack parity tests

Engineering, M, read.

- `tests/fakes/in_process_callers.py` (1,923 lines) re-implements the GATK,
  Clair3, pbrun and Docker stand-ins and emulates `bgzip` pipes. Only the
  DeepVariant side has parity tests (`tests/test_in_process_dv.py`).
- Change: matching parity tests, and a `--real-stand-ins` option for one
  nightly job.

### CI-7. Three tests assert on wall-clock milliseconds

Engineering, S, suspected flake.

- `tests/test_file_origin_detection.py:44` and `:60` (under 50 ms),
  `tests/test_personal_report_evidence.py:606` (under 0.5 s).
- Change: assert scaling between N and 4N, and add a rule to
  `scripts/test_smells.py`.

### CI-8. The checkout-state guard blames tests for writes by other processes

Developer experience, S, read.

- `tests/conftest.py:285-303` fails the session on any change under
  `state/`. A running dev daemon writes there every few seconds, so pytest
  in that checkout fails while the dev app is open.
- Change: attribute writes with a per-session marker, or point the dev
  daemon's CLI state at its own workspace.

### CI-9. Two import-time tool probes cost 2.4 seconds of every collection

Test speed, S, read.

- `tests/test_lineage_haplogroups.py:2076` (1.43 s) and
  `tests/htslib_helpers.py:29` (0.97 s). Collection is 17.5 s for 15,222
  tests.
- Change: resolve `needs_tools` lazily or through the session probe cache.

### CI-10. Lint and type configuration gaps

Engineering, S for ruff and M for mypy, verified for ruff.

- `pyproject.toml:47`: ruff targets `py310` while the project requires
  Python 3.13.
- mypy covers `src` and `scripts` but not the shared test fakes.
- pytest has no `--strict-markers` or `--strict-config`.

### CI-11. Draft routing code can never run

Engineering, S, verified.

- `.github/workflows/pr_ci.yml:24` skips the `changes` job on drafts, so the
  draft flag at `:144` and `:154` is never set. That leaves
  `scripts/ci_changes.py:280-284,504,561` and 18 test references dead.

### CI-12. `app_release_watch.yml` polls hourly although the release triggers it

CI cost, S, verified.

- Cron `37 * * * *` at line 9; `release.yml:322` already dispatches it.
- Change: a daily cron as a backstop.

### CI-13 to CI-15. Process

- **CI-13.** Seven rows in `docs/process_rules.md` passed their review date
  on 2026-12-10, and the weekly efficiency records stopped at week 48. Have
  `ci_weekly_reports.yml` list overdue rows and a missing record.
- **CI-14.** `AGENTS.md` repeats several rules two or three times, and
  prescribes `scripts/ci_capacity.py --wait` (a two-hour poll by default,
  `:411`) without saying to run it in the background. It links to the commit
  attribution policy but doesn't state the trailer ban inline. *Owner
  decision*, because policy files need a PR and owner direction.
- **CI-15.** Scratch output, archived evidence and merged local branches
  have no retention. Add an age-based prune to the `cleanup-worktrees` tool.

## Product surface

### PROD-1. Retired command names fail with no pointer to the new name

Usability, S, verified.

- `wgsextract deps check` prints only `unknown command 'deps'`. `align`
  suggests `sign`.
- The old-to-new map exists as `RENAMED_COMMANDS` in
  `src/wgsextract_cli/core/command_migration.py:54` but only manifest and
  job migration use it.
- Change: have the parser's unknown-command path consult it, and suggest
  leaf matches so `align` offers `reads align`.

### PROD-2. Missing-reference errors don't name the reference or how to get it

Usability, S to M, read.

- `microarray` and `lineage mt`
  (`src/wgsextract_cli/commands/lineage.py:317`) print only that `--ref` is
  required, with error kind `failure`. `call small` links
  `#reference_missing`. `tools needs` already prints the build and the
  install command.
- Change: one helper for every "reference required" failure.

### PROD-3. `ref library --list` doesn't show what `--install` takes

Usability, S, read.

- About 55 rows with no code or index column, duplicate rows for mirrors,
  `MISSING` for anything not installed, and no size.
- Change: add index and code columns, collapse mirrors, say "not installed",
  show catalogued sizes and flag a missing library folder.

### PROD-4. Only 7 of 176 commands have `--dry-run`

Usability, M, read.

- `call small --dry-run` rejects the default caller
  (`src/wgsextract_cli/api/vcf_specs/calling.py:582`). `reads align`,
  `call all`, `call sv`, `call impute` and `ref library --install` have no
  preview.
- Change: start with the default caller and `reads align`; consider a shared
  global option that prints resolved inputs, reference, tools and outputs.

### PROD-5. README's uninstall text contradicts the uninstaller

Docs, S, verified. Fits the docs fast path.

- `README.md:74` says uninstall removes reference data; `uninstall.sh:325-331`
  refuses until the data is moved, and `docs/installation.md:128` agrees
  with the script.

### PROD-6. The site names v0.15.0 as current and says VEP is unavailable on Windows

Docs, S, read.

- `site_src/install.md:7`, `site_src/index.md:73`, `site_src/cli.md:105`;
  `docs/windows.md:280-285` says the default engine runs there.
- Change: take the version from `pyproject.toml` in the site build and
  correct the VEP card.

### PROD-7. `reads align` has no resume

Functionality, M, read from docs and options.

- `docs/step-resume.md` covers `reads realign`, DeepVariant calling,
  `workflow run` and `annotate chain`. `reads align` has neither
  `--no-resume` nor `--force-step`.
- Change: reuse the realign steps, or state the limit in the doc and help.

### PROD-8. Imputing from a microarray file stops one conversion short

Functionality, M, read. Demand is a judgement.

- `docs/imputation.md:9-18` offers genotype-only VCF input, with a GRCh38
  panel. Nothing converts a raw-data text file to VCF.
- Suggestion: let `call impute` accept a raw-data file, or add a converter.

### PROD-9. A CLI-only Windows install has no launcher

Narrowed by the later research: machine-scope installs already write a
launcher, so only user scope is affected.

Install, S to M, read from docs.

- `README.md:62` tells Windows users to run `pixi run wgsextract` from the
  repository directory; `install.sh` writes a launcher on macOS and Linux.
- Change: have `install_windows.bat` write a `wgsextract.cmd`, and document
  its standalone download path.

### PROD-10. Four conventions for fetching data

Usability, M, read. *Owner decision*, because it touches the offline
default.

- Some bare `ref` commands download (`clinvar`, `dbsnp`, `gene-map`,
  `bootstrap`); others need `--download` or `--install`; `vep download` and
  `tools install` are subcommands. Removal has three forms.
- Suggestion: one form, hinted aliases for the old spellings, and every bare
  `ref <name>` reports status.

### PROD-11. Leftover groups and overloaded options after the reorganisation

Usability, M, read.

- Groups: `fastq` holds one command; `bam` and `reads` split the same
  objects; `extract region` overlaps `reads extract`; `vep` cache management
  sits outside `ref`.
- Options: `microarray` has both `--formats` and `--format`; `vcf export`
  and `vcf filter` take both `--gene` and `--genes`; `ref download` uses
  `--out` where 17 commands use `--output`; platform is spelled differently
  on `reads align` and `call`.
- Nine options have no help text, on `lineage y`, `reads archive` and
  `reads restore`. Write those now.

### PROD-12. Site recipes feature developer commands and omit headline features

Docs, M, read.

- Two of seven sections in `site_src/workflows.md` (262-299) are
  `dev fake-data` and `dev benchmark`. The site pages don't mention
  `report make`, `workflow run`, `ancestry`, `call impute`, `mygenomes`,
  `example-genome`, `tools needs` or `tools ready`.
- The README quick start installs a reference before running `info`.
- Change: reorder to `info`, then `tools needs`, then the install line it
  prints.

### PROD-13. Exit codes differ for "something is missing"

Usability, S to M, read on `75aa5c97b` only.

- A missing reference exits 1, missing public data exits 2 (documented as a
  usage error), `tools ready` exits 3 and `tools needs` exits 0.
- Change: one exit code and one message shape, documented in
  `help exit-codes`.

### PROD-14. Nothing checks whether pinned native tools have fallen behind upstream

Install, S to M, read.

- `native/upstream.toml` pins about 17 sources; `scripts/ci_native_upstream.py`
  is offline; `.github/dependabot.yml` doesn't cover them.
- Change: a weekly job that compares each pin with upstream's latest tag and
  keeps one tracking issue current.

### PROD-15. Observations for the owner

No change is designed for these.

- `NOTICE` doesn't list the native rebuilds; their licences live only in
  each recipe.
- The installer is piped from `main` and its checksum comes from the same
  release, which proves integrity but not authenticity.
- Most commands print a "Tested certification" notice as their first line.
- The CLI docs have no "Updating" heading.

## State of the art and best practice

A second pass on 2026-12-16 compared the findings with published practice
and current releases. Each review read the cited code and then researched on
the web. This section records where that research changes a finding, what it
adds, and what it advises against.

- **Standing** is *ahead*, *level* or *behind* published practice.
- **Sources were read by one reviewer.** Version numbers and dates were
  checked against release pages where the reviewer says so; nothing here was
  re-checked by a second pass except the locked htslib versions. Confirm a
  version or advisory at its source before acting on it.
- New items have `SOTA-` IDs. They follow the same rule as the rest of the
  report: no work without an owner-filed or endorsed issue.

### Where the project stands

| Area | Standing | Why |
| --- | --- | --- |
| Test selection, result cache, red-green proof | Ahead | Static floor plus nightly coverage map, dependency-hash cache and a hosted parent-fails gate; most projects have none of the three |
| Merge queue and required checks | Level | One aggregate `required` job and a router, as GitHub recommends |
| Hang bounding, Go race tests, lint config | Behind | No per-test kill, no `testing/synctest` use, ruff target pinned low |
| Reference identity in the callers | Ahead | Exact name and length plus MD5 with no unsafe override, stricter than GATK |
| Build handling in lineage and ancestry | Behind | Header not consulted; three length tables |
| Pseudoautosomal values | Level | All six tables match published coordinates; the structure is the problem |
| Aligners and callers | Level | Most pins current; no pangenome path; validation cites GIAB v4.2.1 only |
| Step journal and resume | Ahead | Keys on settings, tool versions and input identity, and verifies outputs on resume |
| Output publication | Behind | Atomic writes are off by default and leave no in-progress marker |
| Local server security | Level to ahead | Host allow-list, Origin check, per-launch token, narrow Tauri permissions |
| Job delivery in the New UI | Behind | The server side is sound; the client polls |
| API contracts | Behind | Hand-written Go structs; generated TypeScript types unused |
| Privacy posture, reference downloads | Ahead | No telemetry, offline default, pinned and resumable downloads |
| macOS notarisation, updater signing, Actions pinning | Level | |
| Installer authenticity, Windows signing | Behind | Installer served from `main`; no attestations; unsigned Windows installer |
| Upstream and advisory tracking | Behind | No automated watch; see `SOTA-1` |

### Findings the research sharpens or corrects

**CLI core**

- **CLI-1.** The implicit persistence is the real defect and has no
  precedent in git, cargo, uv or pixi; fix it first. Layer the legacy file
  under the workspace file, as git and pixi do, in preference to refusing to
  run. Add an origin view that prints each effective setting with the file
  it came from, like `git config --show-origin`. For the test guard, set
  `HOME` to a throwaway directory in the test task before Python starts,
  which also covers import-time and child-process writes.
  Sources: <https://git-scm.com/docs/git-config>,
  <https://docs.astral.sh/uv/concepts/configuration-files/>.
- **CLI-2.** This is import-time work, so lazy imports alone do not fix it.
  Guard the fix with a test that asserts the policy module is absent from
  `sys.modules` after `--version`, which avoids a wall-clock assertion.
- **CLI-3 and CLI-7.** Standard practice is to split multiallelics, then
  left-align against the FASTA the calls were made on, for both query and
  resource; a FASTA is mandatory for any indel left-alignment. Without one,
  match only single-nucleotide records whose build the header proves, and
  mark indels as not matched. For `CLI-7`, run one uncompressed pipeline
  ending in `sort --threads N -Oz -W` (bcftools 1.25 added threaded sort),
  with no intermediate files. Sources:
  <https://pmc.ncbi.nlm.nih.gov/articles/PMC4481842>,
  <https://samtools.github.io/bcftools/howtos/scaling.html>.
- **CLI-4 and CLI-5.** Build one `resolve_build()` that returns a build with
  an evidence level: sequence MD5, then contig name and length, then length
  heuristic, then sampled REF alleles, then unknown. "Unknown" is a valid
  result and a contradiction is a refusal. `--build` becomes an assertion
  checked against the header. Sampling REF alleles also covers VCFs with no
  contig lengths. GA4GH refget Sequence Collections v1.0.0 (2025) defines an
  order-invariant name-and-length digest for the same purpose;
  `core/ref_library/assets.py:509` already computes a home-grown version.
  Sources: <https://ga4gh.github.io/refget/seqcols/>,
  <https://www.htslib.org/doc/reference_seqs.html>,
  <https://docs.rs/crate/ref-solver/latest>.
- **CLI-8.** Read `environment_name` from `conda-meta/pixi` under
  `sys.prefix`, and use its `environment_lock_file_hash` as the persistent
  key for the version-probe cache. Capture the activation environment once
  per lock hash and reuse it for the JVM tools. Source:
  <https://pixi.prefix.dev/latest/workspace/environment/>.
- **CLI-9.** The values in all six tables match published coordinates (table
  below). The two-base difference in the GRCh38 ploidy template comes from
  bcftools' own preset, whose haploid intervals each end one base short of
  the GRC boundary. Keep that as a named variant or change it, but decide
  explicitly. Keep one table keyed by build with X and Y intervals and a
  source URL, and derive the bcftools ploidy file, the DeepVariant BED and
  the sampling intervals from it. Do not add XTR masking; a 2025 preprint
  found it gives ten times more false positives. The reported 23andMe V2
  template bug was not examined in this pass.
- **CLI-10.** Confirmed as the standard rule: identify the mitochondrial
  reference by MD5 or REF alleles, never by length, and refuse a VCF that
  matches neither rCRS nor CHM13.
- **CLI-11 and CLI-15.** htslib's own benchmark gives the cost: BAM level 6
  takes 3.4 times the encode CPU of level 1 for 11% less disk, and CRAM 3.1
  `archive` decodes at 3.7 times the CPU of `normal` for 10% less disk.
  Write read-once checkpoints at level 1 or uncompressed, and put threads on
  decode stages. Source: <https://www.htslib.org/benchmarks/CRAM.html>.
- **CLI-12.** If the atomic default stays off, add an in-progress marker for
  non-atomic writes, as Snakemake does, so a killed run is detectable
  without doubling disk use. Sources:
  <https://docs.seqera.io/nextflow/cache-and-resume>.
- **CLI-13.** Persist the stamp next to the recorded checksum and reuse the
  key `core/step_identity.py:30-88` already computes. Apply git's "racily
  clean" rule: distrust a stamp taken within the filesystem's timestamp
  granularity of the file's mtime. Stay on SHA-256. Source:
  <https://git-scm.com/docs/racy-git>.

**Server and daemon**

- **SRV-1.** Key the catalogue cache on the installed package version as
  well as the executable path; an in-place upgrade changes the catalogue
  without changing the path.
- **SRV-3.** Prefer a persisted admission sequence over a nanosecond
  timestamp, because wall clocks step backwards. Go 1.27 has a standard
  `uuid.NewV7`, but changing the shipped ID format is a compatibility
  decision the sequence avoids.
- **SRV-8 and GUI-8.** After the fixture-against-schema test, generate the
  Go model structs from the schema so drift cannot compile. Skip runtime
  validation between a client and daemon of the same version.
- **SRV-11.** Set `IdleTimeout` and `MaxHeaderBytes`, and cap connections on
  the remote listener only. Do not set a server-wide `WriteTimeout` or
  `ReadTimeout`: they would cut off event streams and range downloads.
  Go 1.25 added `http.CrossOriginProtection` for cookie-authenticated
  routes. Still an *owner decision*.

**Desktop app**

- **GUI-2.** The daemon serves HTTP/1.1, where browsers allow about six
  connections per origin and each event stream holds one. Three per-job
  streams plus polls and viewer range requests share that budget, so one
  global stream is a correctness margin as well as a simplification.
- **GUI-3.** Prefer a standard `Range: bytes=N-` request on the existing
  raw-log route, with 416 meaning nothing new, over a new offset parameter.
- **GUI-4.** Also refresh once on `visibilitychange`; Chrome checks hidden
  timers about once a minute after five minutes.
- **GUI-6.** A custom ESLint rule on the Svelte template AST fits the
  existing lint setup better than a pattern in the Python lint.
- **GUI-7.** Key the single client error on the stable `code` field, never
  on English text.
- **GUI-12.** One compiler version is not available today. TypeScript 7.0
  has no programmatic API and Microsoft advises Svelte projects to stay on
  6.0. Move `next` to 6.0, share a base config that states the 7.0 defaults
  explicitly, and use one workspace lockfile. Source:
  <https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/>.

**CI and tests**

- **CI-2.** The suggested map plus runtime guard is the Bazel model and is
  sound only if the guard runs on every execution. Generate the
  test-to-command-group map from the existing nightly observation run
  (`scripts/ci_impact_observations.py`), at the in-process dispatch point,
  not as a second hand-declared file. Keep the static import graph for code
  the observations have not seen; the two are complements.
- **CI-5.** `faulthandler_timeout` only dumps tracebacks; the job still runs
  to its limit. Add `pytest-timeout` with a generous ceiling and keep
  faulthandler for the dump.
- **CI-6.** Write one parametrised contract suite that runs against both the
  fake and the real stand-in for each tool, with the real arm nightly.
- **CI-10.** Delete ruff's `target-version` so it is inferred from
  `requires-python`, after confirming no repository code runs in the older
  Pixi environments. Set pytest 9's `strict = true`; the lock makes it
  safe. Narrow mypy's global `ignore_missing_imports` to per-module
  overrides.
- **CI-14.** One 2026 study found agent context files add over 20%
  inference cost without raising task success, while a smaller one found
  lower runtime. The evidence is thin, but it supports stating each rule
  once and moving anything checkable into tooling. Sources:
  <https://arxiv.org/abs/2602.11988>, <https://arxiv.org/abs/2601.20404>.

**Product surface**

- **PROD-1.** Common convention is stronger than a pointer: retired names
  keep running as hidden aliases with a warning on stderr for a stated
  window. Kubernetes requires 12 months or two releases. A pointer-only
  error is the minimum. Which to adopt is an *owner decision*.
- **PROD-4.** `StepJournal` already has a dry-run mode and decision reasons
  (`core/steps.py:226`), so a shared plan output can reuse it.
- **PROD-8.** The standard conversion is: detect the build, run
  `bcftools convert --tsv2vcf` against the matching FASTA, drop no-calls and
  insertion or deletion codes, lift over, then conform alleles to the panel
  and report how many sites were dropped and why. chrX imputation becomes
  feasible after `SOTA-2`.
- **PROD-9. Narrowed.** Machine-scope installs already write
  `wgsextract.cmd` and set the path
  (`scripts/windows_machine_install.ps1:145`). Only the default user scope
  lacks a launcher.
- **PROD-13.** Keep the small exit-code table and do not adopt `sysexits.h`.
  Widen code 3 to "a prerequisite is missing" and keep `tools needs` at 0 as
  a report, with an opt-in option for a non-zero status.
- **PROD-14.** Add an advisory query (OSV or the GitHub advisory database)
  for each repository and each locked htslib, samtools and bcftools version
  to the weekly job. Issue-only output fits better than update PRs, because
  each pin fans out to recipes with hashes and patches.
- **PROD-15.** GitHub immutable releases and artifact attestations are the
  lowest-effort credible setup: lock the tag and assets, add an attestation
  step, serve the install scripts as release assets and document
  `gh attestation verify`. *Owner decision.* Sources:
  <https://github.blog/changelog/2025-10-28-immutable-releases-are-now-generally-available/>.

### New items

**SOTA-1. Locked htslib versions predate a security release.** Security,
*owner decision*. Lock contents verified; advisory read by one reviewer.

- htslib published advisories on 2026-10-27 for versions up to 1.24, fixed
  in 1.25, 1.24.1, 1.23.3, 1.22.4 and 1.21.3. Source:
  <https://www.openwall.com/lists/oss-security/2026/10/27/6>.
- `pixi.lock` carries htslib 1.24 build 0 in the default, dev and imputation
  environments on Linux, and 1.21 to 1.23.1 in optional environments.
  `native/upstream.toml` pins 1.24 for the Windows ARM64 and GLIMPSE2
  builds. macOS default and Windows x64 are on 1.25.
- Cause: `pixi.toml:99-101` and `:65-67` hold Linux bcftools to a build that
  links htslib 1.24 because Delly needs it.
- Options: get 1.24.1 into the solve, or isolate Delly in its own
  environment as on macOS and lift the cap. Not yet known: whether a
  bioconda 1.24.1 build exists, and whether the locked builds carry
  backported fixes.

**SOTA-2. GLIMPSE2 2.1.0 fixes wrong output.** Correctness, M.

- Version 2.1.0 (2026-12-02) fixes an INFO score that was wrong, makes a
  truncated BAM or CRAM an error instead of a silent partial result, and
  fixes switch errors at chunk overlaps. The project pins 2.0.1
  (`pixi.toml:352`), and `docs/imputation.md` relies on the INFO score for
  its confidence filter.
- Output changes, so re-baseline the HG002 fixture. Panels built with 2.0.1
  still load. Source: <https://odelaneau.github.io/GLIMPSE/changelog/>.

**SOTA-3. Other version drift.** Routine.

- bwa-mem3 0.16.0 against 0.19.0, which adds a glibc 2.44 startup-crash fix,
  ALT-aware placement and about 11% lower peak memory. The link at
  `docs/hardware.md:200` points to a repository that no longer resolves; the
  project lives at `fg-labs/bwa-mem3`.
- GATK 4.6.2.0 against 4.7.0.0; the Clair3 native pin 2.0.5 against 2.0.6;
  the YFull tree 14.06 against 14.07; samtools 1.24 against 1.25.
- The ISOGG tree has not changed since 2020; say so in user-facing text.

#### SOTA-3 qualification follow-up (2026-12-24)

[#3075](https://github.com/WGSExtract/wgsextract-cli/issues/3075) (tool and
tree updates): retain locked GATK 4.6.2.0, Bioconda `bwa-mem3` 0.16.0,
WGSE MEM3 0.4.2 / engine 0.16.0, and YFull 14.06.0 for the reasons below.
This qualification changes no shipped pins, scientific output or licence
terms. Clair3 and samtools are handled separately. Evidence is under
`out/3075b/`; the comparisons used base `8b752b648`. Saved GATK VCF bodies
and MEM3 differences were independently rechecked on 2026-12-24
(`recovery-fields.log`). These limited input comparisons do not establish
whole-genome or all-platform equivalence. See the December 26 follow-up
below for the subsequent Bioconda MEM3 update.

**GATK 4.7.0.0: equivalent tested records, incomplete platform support.**
Java 17 ran the locked 4.6.2.0 jar and upstream 4.7.0.0 jar on Linux x64
(SHA-256 hashes recorded in `gatk/jar-sha256.log`). HaplotypeCaller used
diploid calls and, for gVCF, GQ bands 10/20/30/60; GenotypeGVCFs then read
each gVCF.

| Input | Direct VCF rows | gVCF rows | Genotyped VCF rows | Comparison |
| --- | ---: | ---: | ---: | --- |
| Synthetic, 380 reads, chr1:900–1650 | 2 | 5 | 2 | All ordered body fields identical |
| Public NovaSeq HG002, 44,159 alignments, hs38DH chr20:10000001–10200000 | 501 | 8,329 | 501 | All ordered body fields identical |

CHROM, POS, ID, REF, ALT, QUAL, FILTER, INFO, FORMAT and every sample value
matched; all VCF header lines were excluded and not compared. See
`gatk/small.log`, `gatk/real.log` and the compressed VCFs. Flow-mode
MarkDuplicates also matched every SAM body field and non-comment metrics:
381 synthetic records / one duplicate, then 35,399 public Ultima records /
1,643 duplicates in the same chr20 interval (`gatk/markdup.log`). The BAMs
remain in `gatk/markdup/real/`, but the later recheck did not include them. Inputs
and flags are in `scratch/gatk3075.sh` and `scratch/gatkmark3075.sh`.
GATK received BAM, not CRAM; native sidecars were not tested.

The package check (`gatk/availability.log`) found `gatk4` still at 4.6.2.0.
The differently named `gatk4-main=4.7.0.0` has only `linux-64` and `osx-64`
builds. It is not a drop-in cross-platform pin update:

| Platform / route | Missing qualification or artifact for 4.7 |
| --- | --- |
| Linux x64 | `gatk4` 4.7, or an approved switch to `gatk4-main`; optional CUDA PairHMM sidecar still requires GATK 4.6.2.0 / GKL 0.8.11 |
| Intel macOS | `gatk4` 4.7, or an approved switch to `gatk4-main`; no Mac 4.7 runtime comparison yet |
| Linux ARM64 | No `gatk4-main` 4.7 build; local NEON prototype uses GKL 0.8.11 and has no 4.7 qualification |
| Apple Silicon | No `gatk4-main` 4.7 build; optional `--pair-hmm-neon` sidecar requires 4.6.2.0 / GKL 0.8.11; Java fallback also needs qualification |
| Windows x64 | No `gatk4-main` 4.7 build; shipped `gkl=0.8.11-wgse_1` and jar discovery are tied to 4.6.2.0 |
| Windows ARM64 prototype | Not a locked Pixi platform; local NEON prototype uses GKL 0.8.11 and has no 4.7 qualification |

Upstream 4.7 bundles GKL 0.9.1. Reopen when Bioconda `gatk4` 4.7 is
installable on all five locked GATK platforms above, or the owner approves
a `gatk4-main` split or WGSE package. Adoption work includes rebuilding the
PairHMM sidecars and Windows GKL against 0.9.1, then qualifying discovery,
CRAM ingestion and each affected native route on small and realistic inputs.
Version checks in `core/native_pairhmm.py`, `core/pixi_tools.py` and the
sidecar build scripts must not simply be relaxed to accept the new jar.

`pixi.toml` pins `gatk4` to `==4.6.2.0` on all platforms so a lock refresh
cannot adopt 4.7 before that qualification. The locked packages are unchanged.

**MEM3 0.19.0: still lacks the reference-start correction.** These runs
used Linux x64 only, cached or extracted Bioconda binaries, and a local
WGSE 0.4.2 build from #3067 (reference-start correction), not the shipped
WGSE package (`scratch/mem33075.sh`, `scratch/mem3stream3075.py`). Both
unpatched Bioconda 0.16.0 and 0.19.0 fail the MEM2-compatibility fixture:
read5 has POS 1 / MAPQ 0 / NM 77 instead of POS 6 / MAPQ 60 / NM 0.
The local WGSE build passes both compatibility modes (`mem3/small.log`).
The glibc 2.44 startup crash did not reproduce with either Bioconda build.

On public HG00096 mitochondrial reads, both Bioconda builds matched all
271,794 ordered SAM records in each of native, BWA and MEM2 compatibility
modes (`mem3/real-stream.log`). Against corrected WGSE in MEM2 mode,
0.19.0 differs in exactly two records, both at chrM:3 / MAPQ 60 / 100M:

| Read | WGSE AS → upstream AS | Unchanged NM / MD |
| --- | --- | --- |
| SRR062635.747356 | 82 → 74 | 4 / `46A33T3A12G2` |
| SRR062641.15129556 | 95 → 87 | 1 / `65G34` |

All 11 mandatory SAM fields and all tags except AS match. Each record
matches the corresponding before/after record from #3067 (reference-start
decoder correction) in **every field except its renamed QNAME**
(`read656` and `read658` there). These are the same two missing corrections,
not new unexplained differences. See `mem3/real/bwa-mem2.examples.json`,
`mem3/wgse-oracle.log` and `recovery-fields.log`.

Retain the separate Bioconda `bwa-mem3 = "0.16.*"` pin, locked at 0.16.0
on Linux x64/ARM64 and Intel/Apple Silicon macOS. Its realistic comparison
covered only single-end chrM reads. Reopen its upgrade for paired-end,
ALT and other-platform qualification; the missing correction alone does
not distinguish the two Bioconda versions.

For WGSE, reopen for an owner-approved 0.19 candidate port carrying the
correction, with installed compatibility, old-index and CPU/GPU parity
checks. The new upstream suffix-array layouts also need review against
the compact port. No ALT or methylation default change is qualified here.

**YFull: requested 14.07 is absent; 14.08 changes predictions.** The
licensed YFullTeam/YTree history goes directly from 14.06.0 to 14.08.0;
there is no committed `tree_14.07.0.zip` (`yfull/upstream.log`). The YBrowse
`snps_hg38.csv` returned HTTP 200 with an empty body over both HTTP and
HTTPS (`yfull/ybrowse-status.log`). `handoff.md` attributes the 14.08 input
to #2932 (YFull refresh dry run) and its November 5 snapshot. The saved run
JSON records a panel hash, but no 14.08 build metadata is saved here to
verify that input date. Public HG002 and HG005 retained J-C134621 and
D-Y141552, respectively, at QC 1.0; marker counts changed and HG002
ancestral-path derived support
fell from 1,773 to 1,772. This is not full record equivalence.

Nine synthetic probes built from removed branches' old marker paths
changed these seven labels, all at QC 1.0 (`yfull/removed-clades.json`):
J-Y167773 → J-Y30278; L-FT2061 → L-BY106184;
L-Y518350 → L-Y215411; Q-BZ3718 → Q-Z770;
R-V3522 → R-Y199377; R-Y2205 → R-CTS1211;
R-Y497043 → R-Y148788. These are synthetic predictions, **not** approved
mappings for existing reports or observed changes in the two public people.

Owner decision: whether to evaluate 14.08 separately once a fresh licensed,
non-empty `snps_hg38.csv` is available. Until then retain 14.06.0. Any later
adoption needs the complete old/new public panel, changed names/paths/support/QC,
and saved-result read/resume checks. Keep the existing CC BY 4.0 tree and
separate CC BY-SA positions terms; no publication or relabelling of stored
reports is approved by this qualification.

#### SOTA-3 Bioconda MEM3 update (2026-12-26)

Pixi locks the published Bioconda `bwa-mem3` 0.19.0 on all four Unix
platforms. This changes neither the separately built `wgse-bwa-mem3`
pin nor which builds can stand in for BWA-MEM2. Both Bioconda releases
failed the same reference-start assertion on Apple Silicon (`read5`:
POS 1, MAPQ 0, NM 77). The CLI still does not route BWA-MEM2 jobs to
those builds.

On Apple Silicon, 0.16.0 and 0.19.0 wrote identical SAM output except
`@PG` in default, `--compat=bwa-mem`, `--compat=bwa-mem2` and `--fast`
modes. The inputs were 220 synthetic pairs with an ALT contig and the
public HG002 chr20 benchmark (228,844 records in either compatibility
mode; 228,632 with `--fast`). On the synthetic fixture, the two builds
also agreed with ALT interpretation disabled. Both compatibility hashes
for HG002 matched `native/bench/expected.tsv`, both on chr20 and on the
500,000-pair chr1–3 benchmark. The runs used the existing BWA-MEM2 index
format, `-t 2` and `-K 10000000`; evidence is under `out/3075/`.

Native Linux ARM64 (glibc 2.43) also matched the Apple Silicon SAM hashes
for every synthetic ALT test and the full chr20 fixture. On chr1–3
(500,000 HG002 pairs), the two Linux builds matched 1,000,963 ordered
records in each compatibility mode and default mode, and 999,887 in
`--fast` mode, excluding `@PG`. The non-fast hashes matched the fixture
oracles. Both builds again failed the same reference-start assertion;
the routing gate is unchanged. The chr1–3 run peaked at 2.68 GiB
resident memory. The hs38 index alone is 9.38 GiB on disk, too large
for the host's available memory budget.

The December 24 Linux x64 comparison used single-end chrM reads. Full
paired-data parity on x64 and ARM64 (hs38, 5 million HG002 pairs) remains
for the existing `Linux bwa-mem3 parity` workflow; x64 startup on glibc
2.44 has not been verified here. The Intel macOS builds both reported
their version under Rosetta, but mapping requires an AVX2-capable host.
The 0.19 release changes methylation MAPQ when `--meth` is used; WGS
Extract does not select that mode or use the new index layouts.

**SOTA-4. Qualification benchmarks.** M. Validation cites GIAB v4.2.1 only
(`docs/hardware.md:832-848`). Add the GIAB X/Y benchmark, which tests the
ploidy handling directly, and the T2T-based Q100 benchmark.

**SOTA-5. Pangenome-aware calling.** Research spike. DeepVariant reports
about 10% fewer errors with its pangenome-aware mode on BWA-mapped reads,
which needs no realignment. Memory needs on consumer hardware are not yet
known.

**SOTA-6. Selector escape rate.** S. `docs/ci_routing.md:1728` shows the
symbol selector included 48 of 52 observed failures. Classify the four
misses, publish a standing escape-rate figure and trip the existing kill
switch automatically above a threshold.

**SOTA-7. Deterministic race tests in Go.** M. The daemon is on Go 1.27 with
no use of `testing/synctest`, which gives a fake clock and deadlock
detection. It fits `SRV-3`, `SRV-4` and `SRV-6` and the goal of #2294 (race
tests). For Python races, use explicit seam hooks and Hypothesis state
machines; the deterministic-simulation libraries are too young. Source:
<https://go.dev/blog/testing-time>.

**SOTA-8. Windows installer signing.** *Owner decision* (cost and identity).
The NSIS installer is unsigned (`docs/windows.md:550`). Azure Artifact
Signing is the cheapest route found, with eligibility limits for
individuals. Source:
<https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart>.

**SOTA-9. Generated notices and SBOM.** *Owner decision* for the licence
questions. Generate a third-party notices file and a CycloneDX SBOM at
release from the Pixi, Cargo and npm lockfiles. No mainstream generator was
confirmed to read `pixi.lock` directly.

**SOTA-10. Workflow hardening.** S. Add zizmor to the lint task and a
cooldown of a few days to dependency refreshes. Source:
<https://docs.zizmor.sh/audits/>.

**SOTA-11. sambamba sort preference.** S.
`core/alignment/samtools_commands.py:264-317` prefers sambamba for BAM sort
on Linux. sambamba's last release was in January 2023 and its own README
says samtools generally sorts faster. Benchmark it against current samtools
and drop it unless it wins clearly.

**SOTA-12. Smaller items.**

- Apply the racily-clean rule (`CLI-13`) to the library scanner's stamps,
  for filesystems with coarse timestamps.
- Check heteroplasmy depth near mitochondrial positions 1 and 16,569; no
  shifted-reference handling was found. State a NUMT floor in the docs.
- Add `__lazy_modules__` lists now, so heavy imports go lazy when the
  environment moves to Python 3.15.
- State the cost of the `archive` CRAM profile in its help text.
- Relatedness beyond about third degree needs an IBD-segment method beside
  somalier; otherwise state the limit in `docs/relate.md`. Product
  judgement.
- Optional TLS with a user-supplied certificate for the remote listener.
  *Owner decision*; the current advice to use a VPN matches common practice.

### Considered and not recommended

- **Bazel, Pants or learned test selection:** no better precision than the
  current floor at this scale, or far more failure history than exists.
- **XTR masking, DRAGMAP (archived April 2026), Winnowmap, VRS identifiers.**
- **Switching hash to BLAKE3:** with a stamp cache the hash runs once.
- **Paraglide, TypeSpec or Connect RPC migrations:** not worth the move.
- **Filesystem watchers for network libraries:** the kernel cannot see those
  changes.
- **Flatpak:** the sandbox conflicts with launching managed native tools on
  arbitrary paths.
- **`sysexits.h` exit codes:** deprecated by the BSDs.
- **TUF or a self-managed signing key:** not worth it at this size.

### Pseudoautosomal coordinates

1-based inclusive. GRCh38 was checked against the GRC page. NCBI36 is from
the UCSC hg18 description, with the X PAR2 start corrected by one base so
its length matches the Y copy. GRCh37 Y and T2T values were not checked at a
primary source.

| Build | X PAR1 | X PAR2 | Y PAR1 | Y PAR2 |
| --- | --- | --- | --- | --- |
| NCBI36 | 1–2,709,520 | 154,584,238–154,913,754 | 1–2,709,520 | 57,443,438–57,772,954 |
| GRCh37 | 60,001–2,699,520 | 154,931,044–155,260,560 | 10,001–2,649,520 | 59,034,050–59,363,566 |
| GRCh38 | 10,001–2,781,479 | 155,701,383–156,030,895 | 10,001–2,781,479 | 56,887,903–57,217,415 |
| T2T-CHM13v2.0 | 1–2,394,410 | 153,925,835–154,259,566 | 1–2,458,320 | 62,122,810–62,460,029 |

## Checked and found in good shape

- **CLI:** lazy command loading; one parameter source for the parser and the
  API; pipe exit statuses checked; partial, verify, publish for downloads;
  per-contig scatter with correct ploidy partitioning.
- **Daemon:** `go vet` clean; loopback by default; signed per-path file
  grants with identity re-checks; bounded preflight pool; the embedded
  policy copy is guarded by `tests/test_policy_core.py:340`.
- **Desktop app:** startup stays offline; route splitting; shared loading,
  empty and error states; accessibility basics.
- **CI:** every external action is pinned by SHA; every workflow has a
  permissions block; PR workflows carry draft guards and cancelling
  concurrency; meta-tests are about 13% of tests.
- **Product:** every documented command resolves on `61494e8ae`; `install.sh`
  and `uninstall.sh` are careful; `--json` output keeps logs on stderr; the
  offline default held.

## Not covered

- Classic client internals, the Tauri shell and the packagers.
- `go test -race`, `staticcheck` and most of `daemon/internal/runner`.
- Real bundle sizes and end-to-end request latencies.
- The Windows installers beyond a search, and `packaging/` recipe contents.
- DeepVariant and Clair3 runners, the Y-STR and native Yleaf code, and
  `commands/health/`.
- Any analysis on full-size data.
- Flake history from hosted runs.
