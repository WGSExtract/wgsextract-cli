# Slop audit, WGS Extract at 91da16305

Read in full: 3,649 files, 1,247,913 lines (228 shards). 6,831 findings; each was checked by a second agent trying to prove the code is needed. 331 were proven needed; 6,500 confirmed or partly confirmed. Lines below are counted once (overlaps merged; one copy kept per duplicate group).

## duplicate-logic: 2477 findings, 25320 lines (low 4840, medium 17160, high 3320)

Top files: `tests/test_ci_selection.py` (261), `tests/test_contamination.py` (248), `tests/fakes/in_process_callers.py` (238), `tests/test_bam_merge_runs.py` (236), `gui/app/shared/label-types.ts` (228), `tests/test_long_read_qc.py` (219), `tests/test_vcf_table_read_columns.py` (214), `gui/next/tests/person-microarray-stats.browser.mjs` (207), `daemon/internal/library/scanner.go` (185), `tests/test_y_tree_registry.py` (181)

- `gui/app/shared/label-types.ts:3-234` [medium, 228 lines] A handwritten union repeats the generated Classic label inventory.
- `tests/test_long_read_qc.py:46-261` [medium, 202 lines] Several test modules carry a local version of the same samtools virtualization shim.
- `tests/test_contamination.py:57-62` [medium, 200 lines] Optional lazy pysam import is reimplemented throughout the test suite.
- `tests/test_bam_merge_runs.py:52-267` [medium, 170 lines] Several suites maintain near-identical samtools query interceptors.
- `tests/test_child_online_only_approvals.py:37-202` [medium, 150 lines] The child bootstrap embeds a second implementation of the placeholder simulator and read guards.
- `tests/test_y_tree_registry.py:125-281` [medium, 150 lines] Consolidate the copied Y VCF subprocess accelerator.
- `tests/test_reference_consumer_review.py:58-262` [medium, 130 lines] The pysam command interceptor is largely a copy of the microarray suite's interceptor.
- `tests/test_ci_selection.py:95-165` [medium, 125 lines] Three suites maintain copies of the in-process router and its scanner-cache resets.

## dead-code: 483 findings, 4528 lines (low 2283, medium 1453, high 792)

Top files: `src/wgsextract_cli/core/photo_thumbnails.py` (361), `src/wgsextract_cli/server/library_browse.py` (250), `scripts/ci_select_tests.py` (186), `daemon/internal/confined/reparse.go` (160), `daemon/internal/classic/reference_data.go` (156), `src/wgsextract_cli/server/library_lineage.py` (154), `gui/app/tests/platform.test.mjs` (131), `daemon/internal/library/scanner.go` (111), `src/wgsextract_cli/server/job_record.py` (92), `src/wgsextract_cli/commands/ancestry/_cfasta.py` (83)

- `src/wgsextract_cli/core/photo_thumbnails.py:3-366` [medium, 361 lines] The server uses the Go thumbnail implementation exclusively.
- `src/wgsextract_cli/server/library_browse.py:615-826` [high, 212 lines] The Python cached selection entry points are uncalled.
- `daemon/internal/confined/reparse.go:1-34` [high, 160 lines] An obsolete Windows metadata classifier survives only in its own test.
- `src/wgsextract_cli/server/library_lineage.py:259-403` [medium, 145 lines] The Python manifest-to-Library projection has no callers.
- `gui/app/tests/platform.test.mjs:457-585` [low, 131 lines] Orphaned dev reload test harness has no caller or working import.
- `scripts/ci_select_tests.py:9-134` [low, 126 lines] The selector still re-exports a block of private implementation details after the split.
- `daemon/internal/classic/reference_data.go:704-747` [high, 88 lines] Two orphaned size helpers leave a metadata probe used solely by its own test.
- `src/wgsextract_cli/commands/ancestry/_cfasta.py:45-130` [medium, 83 lines] Retired samtools cFASTA reader remains solely for tests

## impossible-case: 652 findings, 1431 lines (low 640, medium 362, high 429)

Top files: `daemon/internal/library/scanner.go` (45), `daemon/internal/jobs/record.go` (38), `gui/next/src/guided/microarray-formats.ts` (34), `daemon/internal/mcp/server.go` (26), `daemon/internal/server/routes_desktop.go` (22), `src/wgsextract_cli/core/pixi_tools.py` (22), `daemon/internal/runner/windows_admin.go` (22), `gui/next/src/tools/context.ts` (20), `src/wgsextract_cli/server/preflight.py` (20), `daemon/internal/runner/test_bundle.go` (18)

- `gui/next/src/guided/microarray-formats.ts:451-458` [medium, 34 lines] Every known non-combined format already has a group label.
- `src/wgsextract_cli/core/pixi_tools.py:721-746` [high, 22 lines] Production implements executable lookup twice to accommodate an incomplete test fake.
- `gui/next/src/tools/context.ts:17-94` [medium, 20 lines] Earlier format rules shadow entries in all three fallback sets.
- `src/wgsextract_cli/server/preflight.py:264-296` [high, 20 lines] Fallback online-only path pass cannot add entries for a real submission.
- `daemon/internal/mcp/server.go:567-577` [medium, 19 lines] No private MCP input path produces native int, int64 or float64 values for these helpers.
- `tests/test_deepvariant_staging.py:316-329` [low, 14 lines] The version-probe exception wraps a shim that already passes version probes through.
- `daemon/internal/jobs/record.go:2736-2753` [low, 13 lines] The extra lead-byte length decoder duplicates the standard library's verdict.
- `scripts/build_microarray_ref_bases.py:96-113` [medium, 13 lines] A broad fallback silently generates incomplete or uncorrected reference-base tables.

## noop-wrapper: 225 findings, 1112 lines (low 497, medium 459, high 156)

Top files: `daemon/internal/policy/licenses.go` (50), `src/wgsextract_cli/core/variant_confidence.py` (42), `daemon/internal/policy/clinical.go` (30), `daemon/internal/policy/protection.go` (30), `src/wgsextract_cli/commands/dev/benchmark/execution.py` (29), `gui/next/src/dev-build-bar.ts` (28), `gui/app/shared/policy.ts` (19), `tests/test_analyze_comprehensive.py` (18), `daemon/internal/server/storage_placement.go` (18), `src/wgsextract_cli/commands/workflow/run.py` (17)

- `daemon/internal/policy/licenses.go:173-219` [medium, 43 lines] Licensing field getters have no runtime consumers
- `src/wgsextract_cli/core/variant_confidence.py:68-106` [medium, 30 lines] Re-export constants and option-help strings with no consumers here
- `src/wgsextract_cli/commands/dev/benchmark/execution.py:115-141` [low, 29 lines] A single-use result wrapper forwards ten keywords.
- `gui/next/src/dev-build-bar.ts:1-28` [medium, 28 lines] The Next UI's dev-build-bar module only re-exports its shared implementation.
- `daemon/internal/policy/protection.go:46-76` [high, 23 lines] Accessors merely return public record fields
- `gui/app/shared/policy.ts:1525-1543` [medium, 19 lines] Four tool policy projection helpers are used only by their field tests.
- `tests/test_analyze_comprehensive.py:57-78` [low, 18 lines] Four private wrappers only import and forward
- `daemon/internal/policy/clinical.go:177-197` [medium, 18 lines] Three narrow clinical accessors have no production caller

## over-engineering: 246 findings, 1105 lines (low 500, medium 499, high 106)

Top files: `tests/test_github_actions_policy.py` (87), `gui/next/src/guided/microarray-formats.ts` (36), `tests/test_lab_housekeeping.py` (35), `tests/test_workflow_readiness.py` (30), `daemon/internal/server/response_schema_contract_test.go` (24), `tests/test_server_preflight_yfull_refs.py` (23), `tests/test_typing_str_structured.py` (23), `daemon/internal/library/mygenomes.go` (22), `daemon/internal/library/scanner.go` (21), `tests/test_keep_awake.py` (20)

- `tests/test_github_actions_policy.py:596-717` [medium, 87 lines] The test module carries a second YAML parser that misreads valid filters.
- `gui/next/src/guided/microarray-formats.ts:533-540` [medium, 36 lines] The matrix stores a per-format file count that never varies within its only counted kind.
- `tests/test_lab_housekeeping.py:100-145` [low, 35 lines] Housekeeping fixture rebuilds subprocess dispatch for two fixed probes
- `tests/test_workflow_readiness.py:105-147` [medium, 30 lines] Workflow concurrency is parsed by a second, hand-written YAML reader.
- `daemon/internal/server/response_schema_contract_test.go:985-1023` [medium, 24 lines] A per-fixture schema exception framework has zero exceptions.
- `tests/test_server_preflight_yfull_refs.py:108-144` [medium, 23 lines] The fixture implements a FASTA parser and sequence-dictionary writer despite having samtools dict available on both paths.
- `tests/test_typing_str_structured.py:372-414` [medium, 23 lines] This suite builds a bespoke fixture cache beside the shared atomic fixture cache.
- `tests/test_keep_awake.py:21-45` [low, 20 lines] Use one path to create the fixture's one-record BAM.

## test-cannot-fail: 328 findings, 593 lines (low 286, medium 289, high 18)

Top files: `tests/test_phase7_import_decoupling.py` (45), `tests/test_ci_phase3_efficiency.py` (39), `tests/test_policy_limits_redaction.py` (38), `gui/next/tests/person-quick-fixes.test.ts` (36), `daemon/internal/server/config_layering_test.go` (24), `daemon/internal/jobs/preflight_test.go` (19), `daemon/internal/winjob/proctree_windows_test.go` (15), `gui/next/tests/person-microarray-stats.browser.mjs` (15), `tests/test_cli_online_only.py` (14), `tests/test_logic.py` (14)

- `tests/test_phase7_import_decoupling.py:115-159` [medium, 45 lines] The non-vacuity check hardcodes 45 module paths unrelated to this guard.
- `tests/test_ci_phase3_efficiency.py:253-290` [low, 38 lines] The scenario checks exercise an implementation written inside the test, not the workflow.
- `tests/test_policy_limits_redaction.py:32-77` [medium, 38 lines] The import-shape test does not check whether central policy controls anything.
- `daemon/internal/server/config_layering_test.go:180-203` [medium, 24 lines] The test checks independently constructed managers echo options rather than testing how the daemon configures jobs.
- `gui/next/tests/person-quick-fixes.test.ts:266-283` [low, 18 lines] A separate copy-conflict case repeats the VCF case in the preceding table.
- `daemon/internal/winjob/proctree_windows_test.go:21-33` [medium, 15 lines] The runtime layout assertions cannot fail in a test binary that compiles.
- `gui/next/tests/person-microarray-stats.browser.mjs:647-668` [medium, 15 lines] Remote File Detail checks descendants of locators already absent on that page.
- `tests/test_cli_online_only.py:1030-1043` [low, 14 lines] The trailing negative case checks the fake launcher itself, not WGS Extract.

## unused-param-or-var: 328 findings, 554 lines (low 371, medium 130, high 53)

Top files: `tests/server_preflight_client.py` (19), `daemon/internal/server/routes_p5s2_parity_test.go` (14), `daemon/internal/server/routes_ops_mcp_test.go` (13), `scripts/_ci_select_cli_groups.py` (12), `daemon/internal/jobs/record.go` (11), `gui/next/tests/about.browser.mjs` (10), `daemon/internal/jobs/jobs_test.go` (10), `daemon/internal/library/photo.go` (9), `daemon/internal/library/mutations.go` (9), `daemon/internal/jobs/sex.go` (9)

- `tests/server_preflight_client.py:780-806` [low, 18 lines] The in-process factory takes eight native-daemon options it does not implement.
- `daemon/internal/server/routes_p5s2_parity_test.go:28-38` [low, 13 lines] Recorded calls are unread and several injectable errors are never set.
- `daemon/internal/jobs/record.go:2219-2232` [medium, 11 lines] The parser returns four values which no caller reads.
- `daemon/internal/library/photo.go:82-94` [low, 9 lines] DetectedPhoto stores timestamps and a folder that no consumer reads.
- `gui/next/tests/about.browser.mjs:13-89` [low, 9 lines] About fixture carries a never-selected failure response and a setter no test consumes
- `daemon/internal/jobs/sex.go:189-194` [medium, 9 lines] Sex lookup threads a timestamp comparator that is discarded.
- `daemon/internal/runner/contigs.go:300-314` [high, 9 lines] The metadata parser individually decodes three values it never uses.
- `daemon/internal/server/routes_p5s3b_viewer_test.go:31-37` [low, 8 lines] Four fixture fields are populated but never read.

## redundant-comment: 419 findings, 534 lines (low 512, medium 15, high 7)

Top files: `tests/test_online_only_files_remaining.py` (18), `src/wgsextract_cli/core/command_migration.py` (15), `tests/test_analyze_comprehensive.py` (9), `src/wgsextract_cli/commands/dev/fake_data.py` (9), `src/wgsextract_cli/core/constants.py` (8), `gui/app/tests/wgsextractd-bin-missing-go.test.mjs` (8), `gui/next/tests/tools.browser.mjs` (8), `tests/test_command_renames.py` (7), `daemon/internal/viewer/remote_files_reference_indexes_test.go` (7), `tests/test_smoke_real_expert.py` (6)

- `tests/test_online_only_files_remaining.py:135-137` [low, 18 lines] Old review checklist banners repeat tests and refer to historical source offsets.
- `src/wgsextract_cli/core/command_migration.py:130-279` [low, 15 lines] Temporary reorganization phase labels remain in the migration lookup table.
- `tests/test_analyze_comprehensive.py:660-678` [low, 8 lines] Scratch commentary on needing a reference conflicts with final arguments
- `src/wgsextract_cli/core/constants.py:324-334` [low, 8 lines] A bootstrap changelog sits beside the active version pin.
- `gui/app/tests/wgsextractd-bin-missing-go.test.mjs:301-301` [low, 8 lines] Remove numbered comments that duplicate the setup and assertions.
- `daemon/internal/viewer/remote_files_reference_indexes_test.go:633-665` [medium, 6 lines] Replace the fixture's abandoned arithmetic with the actual overflow layout.
- `tests/test_dependency_probes.py:215-215` [low, 5 lines] Section captions repeat the named tests that immediately follow.
- `tests/test_smoke_real_expert.py:120-120` [low, 5 lines] Classes retain historical shell-port notes rather than documenting coverage.

## unneeded-legacy: 40 findings, 248 lines (low 70, medium 151, high 27)

Top files: `gui/tools/devconfig.py` (45), `gui/next/src/locale.ts` (25), `src/wgsextract_cli/cli/parser.py` (21), `src/wgsextract_cli/commands/ancestry/relate.py` (18), `tests/fake_tools.py` (13), `src/wgsextract_cli/server/disk_reservations.py` (11), `src/wgsextract_cli/core/warnings.py` (10), `tests/test_bam_commands.py` (7), `src/wgsextract_cli/core/alignment/_chunk_groups.py` (6), `gui/next/tests/convert.browser.mjs` (6)

- `gui/tools/devconfig.py:8-93` [medium, 45 lines] Private TOML implementation supports interpreters below the documented minimum
- `gui/next/src/locale.ts:117-149` [medium, 25 lines] Full-locale lazy loading remains solely for tests of that obsolete path.
- `src/wgsextract_cli/cli/parser.py:202-246` [medium, 21 lines] Argparse compatibility probes support Python versions below the package floor.
- `src/wgsextract_cli/commands/ancestry/relate.py:50-67` [medium, 18 lines] Six kinship constants are re-exported without any repo consumer
- `tests/fake_tools.py:1-14` [low, 13 lines] The compatibility-only facade has one remaining test importer.
- `src/wgsextract_cli/server/disk_reservations.py:22-33` [low, 11 lines] Four internal imports are unnecessarily marked as re-exports.
- `src/wgsextract_cli/core/warnings.py:195-204` [medium, 10 lines] The legacy realignment-time warning is called only by its test.
- `tests/test_bam_commands.py:414-423` [low, 7 lines] The test router retains a legacy bam fallback that no call uses.

## other: 1277 findings, 238 lines (low 101, medium 74, high 63)

Top files: `tests/test_deps_ready.py` (37), `tests/test_vcf_annotations.py` (20), `daemon/internal/server/routes_ops_native.go` (10), `tests/test_longrun.py` (9), `tests/test_workflow_readiness.py` (8), `src/wgsextract_cli/server/worker.py` (8), `daemon/internal/classic/registry.go` (8), `tests/test_config_layering.py` (7), `daemon/internal/mcp/server.go` (7), `daemon/internal/server/server.go` (7)

- `tests/test_deps_ready.py:284-316` [low, 37 lines] The extra test cache can return outdated Conda package evidence.
- `tests/test_vcf_annotations.py:28-60` [low, 20 lines] Eleven identity re-exports expand one import into eleven blocks
- `daemon/internal/server/routes_ops_native.go:423-438` [high, 10 lines] Route-level capabilities cache bypasses the evaluator's runtime-keyed cache.
- `tests/test_longrun.py:278-304` [medium, 9 lines] A scheduling race can miss the pre-wait signal timing the test claims to cover.
- `src/wgsextract_cli/server/worker.py:196-204` [medium, 8 lines] The default failure call restates its callee’s defaults.
- `daemon/internal/classic/registry.go:265-275` [medium, 8 lines] The hand-written comparison is shorter with strings.Compare.
- `tests/test_config_layering.py:326-353` [low, 7 lines] The worker test's timeout does not cover its blocking pipe reads.
- `tests/test_workflow_readiness.py:830-849` [medium, 7 lines] The draft workflow guard silently skips valid YAML formatting.

## debug-leftover: 25 findings, 73 lines (low 61, medium 8, high 4)

Top files: `gui/next/tests/person-photo.browser.mjs` (18), `gui/next/tests/person-sex-detect.browser.mjs` (14), `tests/test_ci_embedded_scan_superset.py` (9), `tests/test_microarray_real_data.py` (7), `gui/next/tests/learn.browser.mjs` (5), `tests/test_analyze_comprehensive.py` (4), `daemon/internal/server/state_files_streams_child_lifecycle_unix_test.go` (4), `daemon/internal/jobs/preflight_pool_test.go` (3), `tests/test_chunked_realign.py` (2), `gui/examples/WGSExtract/scripts/windows/uninstall-wgsextract.ps1` (2)

- `gui/next/tests/person-sex-detect.browser.mjs:730-741` [low, 14 lines] A routine browser test still writes four issue-specific screenshots on every Chromium run.
- `gui/next/tests/person-photo.browser.mjs:545-554` [low, 10 lines] The busy-state assertion writes two unused issue screenshots.
- `tests/test_ci_embedded_scan_superset.py:41-54` [low, 9 lines] Widening counters only feed a passing-test print.
- `gui/next/tests/person-photo.browser.mjs:466-483` [low, 8 lines] The main photo regression produces screenshot artifacts unrelated to its verdict.
- `tests/test_microarray_real_data.py:112-187` [low, 7 lines] Five progress/debug prints are unrelated to pass or failure.
- `gui/next/tests/learn.browser.mjs:422-422` [low, 5 lines] Ordinary browser tests still write hard-coded issue/inspection screenshots.
- `daemon/internal/jobs/preflight_pool_test.go:73-86` [medium, 3 lines] Warm-call stopwatch only feeds a successful-test log.
- `tests/test_analyze_comprehensive.py:681-690` [low, 2 lines] Smoke test prints both captures and ignores CLI failure

## High-severity bugs (151)

- `daemon/internal/auth/sessions.go:303` Fail-closed reload clears sessions but can leave their active streams uncanceled. — trigger: Desktop status refresh encounters an unreadable session store while a stream is open.
- `daemon/internal/jobs/manager.go:1909` Close can report success with terminal records still unsaved. — trigger: The last worker's terminal write fails transiently after its running state was persisted and no later job triggers a retry before Close.
- `daemon/internal/jobs/record.go:1376` The remote basename fallback is not separator-independent. — trigger: A Unix daemon projects a saved Windows directory output ending in a backslash into a remote job result.
- `daemon/internal/library/mygenomes.go:1577` A dataless policy setup failure reports an absent registry. — trigger: A macOS library snapshot cannot establish the thread policy before reading a configured registry.
- `daemon/internal/library/mygenomes.go:2163` Reader and writer disagree on upgrading a workspace with no schema. — trigger: Edit a folder override in a schema-less workspace with a matching file fingerprint and current detector version but obsolete recorded build.
- `daemon/internal/library/mygenomes.go:2534` The grouped migration can discard a removal that the catalog could not save. — trigger: Start with a removed catalog person and a valid legacy assignment while the catalog is readable but not writable and the registry is writable.
- `daemon/internal/library/scanner.go:1193` The fast resolver can serve stale registry-alias metadata. — trigger: Cache a catalog-excluded file made visible by a registry assignment through a link in an unscanned browse sibling, then remove just the link.
- `daemon/internal/runner/test_bundle.go:641` A single report/log destination corrupts output while still returning success — trigger: Run a passing test-bundle plan with --report and --log naming the same file.
- `daemon/internal/runner/uninstall_bundle.go:132` Failed settings migration can still delete the legacy copy — trigger: RunBundleUninstall, even in PrintWorkspace mode, cannot copy legacy settings into an unwritable destination and finds no workspace or legacy path references.
- `daemon/internal/runner/workspace.go:338` Marking copied scripts executable can change permissions outside the workspace. — trigger: A POSIX directory bundle copied into a managed workspace includes a .sh symlink to an existing user-owned file.
- `daemon/internal/server/artifact_save.go:338` The no-overwrite fallback can overwrite a concurrently created destination. — trigger: On a filesystem without hard-link support another application creates the browser save destination after the fallback existence check.
- `daemon/internal/server/job_server_action.go:235` A lost submission response can cause the same job to run upstream and locally. — trigger: An upstream action is accepted but its response misses the submission deadline while the parent request remains live.
- `daemon/internal/server/routes_data_catalog.go:27` Catalog refresh can use a stale update-check preference. — trigger: Disable startup update checks during catalog refresh runtime detection while leaving network mode full.
- `daemon/internal/server/routes_desktop.go:2282` Large positive working-copy settings can be persisted as a negative integer. — trigger: Save working_copy_idle_hours of 1e20 through the Next settings route with the correct config path and target.
- `daemon/internal/server/routes_next_references.go:701` Folder creation does not stay confined to the tree it validated. — trigger: The filesystem tree changes during a confirmed reference-folder creation after the target list was validated.
- `daemon/internal/server/server.go:994` The bundle generation check does not protect workspace publication. — trigger: Pause managed action startup after its manager check, then let a bundle switch stop the child and clear the workspace before draining that action.
- `daemon/internal/server/server.go:1185` The generation guard is released before publishing state. — trigger: Pause a no-restart allowed-roots apply after its generation check, change workspace, and finish a newer roots removal before resuming the old apply.
- `daemon/internal/server/workspace_move.go:740` Folder move checks the expected config value before acquiring its write lock. — trigger: Another settings writer saves B after the move validates A but before it finishes transferring A to C.
- `daemon/internal/server/workspace_move.go:630` Workspace relocation patches bundle state with a stale whole-document snapshot. — trigger: During workspace relocation a concurrent bundle-state request appends a finished job after the move reads state but before it takes the settings lock.
- `daemon/internal/viewer/cfasta.go:271` Truncated consensus sequence can be reported as a successful full window. — trigger: Open a plain cFASTA truncated to four bases with a stale eight-base FAI entry and request [0,8) through the viewer.
- `daemon/internal/viewer/cfasta.go:639` Insertion sequence read failures silently erase insertions from successful responses. — trigger: Request a compressed consensus slice with a readable insertion anchor and an indexed insertion in a different, damaged BGZF block.
- `daemon/internal/viewer/remote.go:265` Concurrent forget and import can make memory and disk disagree. — trigger: Pause remote forget after its stateMu unlock and complete a new import with a different request ID before forget acquires opMu.
- `gui/app/web/src/client/gene-page.ts:260` An old gene fix response can write into a replacement bundle's client state. — trigger: Close the gene pane while a successful fix response is delayed, switch bundles, then deliver the old response.
- `gui/examples/WGSExtract/scripts/windows/wgsextract-msys2.ps1:31` Failed ACL application is not retried on an owned folder — trigger: Run legacy Windows setup in the SID-based folder, fail icacls after directory creation, then retry.
- `gui/scripts/dev.py:179` Signing autosetup silently drops recognized packaging configuration. — trigger: Run signing autosetup on a developer config containing packaging.app_version with no version environment override.
- `gui/scripts/validate-windows-tauri-lifecycle.ps1:155` Task access reconciliation can discard an intended access removal. — trigger: Run elevated broker maintenance on a matching existing task with both the legacy Users and desired individual access entries.
- `gui/tools/localization/locale_linter/rules.py:249` Hash refresh can rewrite a line inside a target-only multiline string — trigger: Run hash refresh with a source title and a target-only triple-quoted description containing a literal title = "Bonjour" # i18n-source-hash:deadbeef line.
- `packaging/wgse-clair3/test_streaming.py:24` Fixture preparation recursively deletes a caller-supplied path — trigger: Run test_streaming.py --prepare-only with a populated directory in the Clair3 test environment.
- `scripts/ancestry_reference/dense.py:136` An existing dense-counts cache overrides changed scientific inputs. — trigger: Rebuild regions with populations reassigned between unchanged region names and run dense again in the same work directory.
- `scripts/ancestry_reference/package.py:204` Python optimization silently disables scientific input validation. — trigger: Run package under Python -O with a train BIM carrying an incorrect reference allele at a covered GRCh38 site.
- `scripts/ancestry_reference/regions.py:557` The validator ignores the panel's pinned base digest. — trigger: Validate a regions-v2 panel against a base with ref and alt exchanged on a subset of the same shared rows.
- `scripts/benchmark_microarray_coverage.py:386` Replacing an input in place with a same-size file silently reuses old scores. — trigger: Resume coverage after replacing a same-length config path with one pointing to a different target table, leaving the config file size unchanged.
- `scripts/benchmark_microarray_coverage.py:503` The aggregate summary includes the sample identifier. — trigger: Run coverage using an identifiable truth sample name and share summary.json as the documented aggregate-only result.
- `scripts/build_23andme_b36_template.py:89` The minimum independent-file threshold is actually a row count. — trigger: Supply an otherwise qualifying build-36 v2 file containing five rows for one novel ID with --min-files 5.
- `scripts/build_benchmark_dataset.py:196` Reads crossing the right edge can extend beyond the mini-reference. — trigger: The dataset builder selects overlapping alignments such as a 100M record on 20 starting at 10999950.
- `scripts/build_dbsnp_common.py:213` COMMON detection does not check the same INFO tokens as output generation. — trigger: Run filter on a locally indexed input with INFO `COMMON;RS=9999;VC=SNV` for an ID outside the old bitmap.
- `scripts/build_microarray_ref_bases.py:96` A broad fallback silently generates incomplete or uncorrected reference-base tables. — trigger: Pass a recognized delta body with a bad operation and a unique insertion requiring a position correction via --templates.
- `scripts/build_microarray_rsid_map.py:45` The history builder omits rsIDs found only in delta-coded templates. — trigger: Include a delta insertion +rs123 in an additional template root where that withdrawn ID occurs nowhere else and is not visited from another ID.
- `scripts/build_panel_annotations.py:236` The T2T panel asset labels unchanged rCRS intervals as CHM13 chromosome coordinates. — trigger: Request an unpadded MT-ND1 BED on original CHM13v2.0 using health panel bed.
- `scripts/build_prebuilt_indexes.py:170` Concurrent builds of the same output can share and truncate a staging file. — trigger: Run two sidecar builds concurrently with the same final name and out directory but different local input revisions.
- `scripts/build_theytree_tree.py:128` FASTA audit can use a non-Y sequence or concatenate recognized records — trigger: Pass --t2t-fasta a whole assembly with chromosome 1 first and Y named NC_060948.1.
- `scripts/build_theytree_tree.py:663` Structured insertions skip the text parser's allele validation — trigger: Build an rCRS-rooted mtDNA snapshot with a child mutation containing pos 5 and type INS but no alt.
- `scripts/build_theytree_tree.py:685` Reversed deletion ranges silently erase mutations — trigger: Include 8283-8281d on a child edge of an mtDNA snapshot.
- `scripts/build_theytree_tree.py:926` Bundle construction can pair a replacement FASTA with obsolete support files — trigger: Supply support files with an indexed FASTA and override it with --rcrs-fasta using a different header and wrapping.
- `scripts/build_ystr_panel.py:632` Combining overlapping tracts can shorten their union — trigger: Build with a cached STRBase assembly defining two sum-marker cores whose widened intervals are [100,150) and [120,140).
- `scripts/bwa_mem3_qualification.py:358` The full call pass and truth scoring have different default chromosome scopes — trigger: Run full qualification without --region on a reference and truth BED/VCF covering chrX as well as the autosomes.
- `scripts/bwa_mem3_qualification.py:645` Qualification receipts do not cover indexes actually used during truth scoring — trigger: Change a FASTA index contig length between slice and full qualification without changing the FASTA or pinned files.
- `scripts/ci_cache_replay.py:57` Cache replay adopts and removes worktrees that the current invocation did not create. — trigger: Run replay with a previously interrupted replay worktree containing uncommitted edits under scratch/cache-replay-trees.
- `scripts/clean_outputs.py:55` Explicit cleanup targets need not be ignored or scratch directories. — trigger: Pass src as an explicit target to pixi run clean.
- `scripts/installlab/docker_machine.py:63` A failed Docker launch can remove a container the lab did not create. — trigger: A Linux lab run randomly picks the same eight-hex suffix as an existing live lab container and docker run refuses the name collision.
- `scripts/pgs_reference/package.py:240` NaN sums pass the base-reference identity check — trigger: Run package --base with a NaN in one training row of the shared score correction and a mismatched training sample elsewhere.
- `src/wgsextract_cli/commands/_help_catalog/lookup.py:10` Copy-pasting the allele-specific lookup example redirects stdout instead of passing the allele. — trigger: Paste the unquoted T>C lookup example into a POSIX shell in a directory with an existing writable file named C.
- `src/wgsextract_cli/commands/_lineage/cfasta_yprivate.py:50` A same-length but different chrY reference silently changes reported private SNVs. — trigger: Run lineage y-private on a cFASTA declaring a chrY M5 with an unmanaged same-length reference differing at an unlisted callable site.
- `src/wgsextract_cli/commands/_lineage/chm13.py:36` A partially missing genotype is remapped as a confident call. — trigger: Run lineage mt on a CHM13 all-sites VCF with a reference-only call elsewhere and GT 0/. at 9631 C>T.
- `src/wgsextract_cli/commands/_lineage/chm13.py:152` A no-call record incorrectly satisfies the reference-evidence gate. — trigger: Run lineage mt on a CHM13 variant-only VCF missing 9631 with one extra <NON_REF> row carrying GT ./..
- `src/wgsextract_cli/commands/_lineage/yprivate.py:438` VCF filtering can keep a split allele that did not pass the candidate gates. — trigger: Run lineage y-private --min-af 0.7 --min-alt-reads 5 with overlapping high-quality unknown A>C,G (GT 1/2, AD 5,20,1) and A>G (GT 1/1, AD 5,20) at a masked site.
- `src/wgsextract_cli/commands/_lineage/yprivate.py:449` A failed recompression or index step can destroy the previous candidate VCF. — trigger: Rerun lineage y-private over an existing indexed result and have bgzip fail after the destination is opened.
- `src/wgsextract_cli/commands/ancestry/_cfasta.py:211` Painting cache ignores which gVCF sample was selected — trigger: Paint sample A then sample B from the same multisample gVCF into the same folder with the same reference.
- `src/wgsextract_cli/commands/ancestry/_relate_vcf.py:230` A present incompatible allele record can become a fabricated hom-ref call — trigger: Run ancestry relate with a variants-only VCF passing the WGS fill gates and an A>C homozygote at a panel A>G site.
- `src/wgsextract_cli/commands/ancestry/roh.py:545` A no-marker failure publishes a header-only marker output — trigger: Rerun ancestry roh over an existing report with no shared markers and successful header-only bcftools output.
- `src/wgsextract_cli/commands/annotate/annotation_helpers.py:132` A fixed partial filename lets concurrent filters interfere. — trigger: Start two annotation filters with the same destination and let the second open the shared partial before the first publishes.
- `src/wgsextract_cli/commands/annotate/chain_publish.py:97` Publishing a replacement chain VCF can leave an obsolete short-name index beside it. — trigger: Publish a GTEx-only chain over chain_annotated.vcf.gz with an existing chain_annotated.vcf.csi.
- `src/wgsextract_cli/commands/annotate/custom.py:110` Custom annotation writes directly to a name that can be an input. — trigger: Run custom annotation on an indexed annotated.vcf.gz with its parent as the output folder.
- `src/wgsextract_cli/commands/annotate/resource_cache.py:28` Replacing an input with the same length and mtime can reuse the old normalized resource. — trigger: Replace a cached annotation source with a different same-size file at the same path, preserving its modification time and other normalization inputs.
- `src/wgsextract_cli/commands/call/clair3.py:367` An ambiguous multi-reference CRAM index can be treated as proof there are no reads. — trigger: Request Clair3 gVCF evidence for a CRAM whose supplied CRAI lists only -2 slices when Clair3 returns a merged VCF but no gVCF.
- `src/wgsextract_cli/commands/call/extract.py:102` Mitochondrial calls write and delete a predictable temporary BAM alongside user files. — trigger: Call mitochondrial variants for sample.bam in a folder already containing an unrelated sample_MT_temp.bam.
- `src/wgsextract_cli/commands/call/phasing.py:505` Rephasing can overwrite the input VCF without warning. — trigger: Run call phase on out/phased.vcf.gz with out as the destination and select one region of a larger VCF.
- `src/wgsextract_cli/commands/consensus/cfasta.py:709` Female-sample check parses a complete header as a single evidence line. — trigger: Generate whole-genome cFASTA from a VCF with a normal fileformat line followed by reference evidence declaring female sex and a reference containing chrY.
- `src/wgsextract_cli/commands/dev/benchmark/runner.py:150` Two runs started in the same second share one directory. — trigger: Launch two benchmarks under the same output root in one second and cancel one after both start writing steps.
- `src/wgsextract_cli/commands/dev/fake_data.py:393` Streaming BAM generation can delete an existing fake.sam it never created. — trigger: Generate a streaming fake BAM in a directory containing a pre-existing fake.sam.
- `src/wgsextract_cli/commands/health/common.py:223` An empty typing result deletes any existing file at its default outside-call path. — trigger: Place a manually curated s.hla.pharmcat.tsv in the output directory and run HLA typing for s.bam with no confident HLA-A or HLA-B calls.
- `src/wgsextract_cli/commands/health/cyp2d6.py:260` A failed Cyrius run can replace one half of a previous report pair. — trigger: Rerun CYP2D6 over a valid report pair when Cyrius exits zero with only a new TSV.
- `src/wgsextract_cli/commands/health/hla.py:207` A T1K run can pass and reuse stale genotype or allele outputs. — trigger: Reuse a folder for another same-stem alignment when T1K exits successfully but omits the genotype file.
- `src/wgsextract_cli/commands/health/long_read_repeats.py:270` STRkit's explicit ploidy overrides omit accession-named sex contigs. — trigger: Run health repeats with STRkit, male sex and one explicit X copy on matching GRCh38 accession-named reads and reference.
- `src/wgsextract_cli/commands/health/pharmcat_evidence.py:535` Lowercase definition REF alleles bypass deduplication after synthesis. — trigger: Run health PGx with a custom PharmCAT directory containing two lowercase REF a definitions at one absent site with matching A sequence and callable companion evidence.
- `src/wgsextract_cli/commands/health/repeats.py:409` A custom repeat's arbitrary ID can trigger an unrelated disease classification. — trigger: Supply a custom catalog with a chr1 repeat named HTT and well-supported alleles of 20 and 45 repeats.
- `src/wgsextract_cli/commands/health/smn.py:225` A failed SMN publication can discard a prior successful report. — trigger: Rerun SMN with valid staged reports on another volume and run out of space copying the second file.
- `src/wgsextract_cli/commands/inspect/render.py:383` Concurrent exact coverage runs share one staging file. — trigger: Start two exact coverage runs for one uncached destination and let one rename the shared temporary file while the other still writes it.
- `src/wgsextract_cli/commands/lineage.py:479` A successful exit without a new Haplogrep report can reuse a previous sample's result. — trigger: Run lineage mt for a second sample in the same directory when Haplogrep passes version checks but exits zero from classify without writing a report.
- `src/wgsextract_cli/commands/lookup/gene.py:109` The terminal reports partial gene-filter counts as if they cover all carried variants. — trigger: Run lookup gene for a locus with 5,001 carried variants and the only ClinVar P/LP match in row 5,001.
- `src/wgsextract_cli/commands/methylation.py:693` Atomic pileup mode does not publish or roll back the file set together. — trigger: Rerun methylation pileup in atomic mode and fail the BED replacement after the summary has committed.
- `src/wgsextract_cli/commands/microarray/chm13.py:386` The CHM13 VCF route bypasses microarray safeguards for tagged imputed calls. — trigger: Make a CHM13 kit from a tagged imputed VCF with a mapped ImpLowConf A/G call and general FILTER gating off.
- `src/wgsextract_cli/commands/qc/contamination.py:302` A successful rerun can register the previous run's ancestry result. — trigger: Rerun contamination for the same stem after an earlier ancestry report when VerifyBamID2 produces a valid selfSM but no new Ancestry file.
- `src/wgsextract_cli/commands/qc/vcf_tools.py:207` Both engines can mistake an old report for one generated by the current run. — trigger: Rerun Granite on updated calls with the same stem and output directory using a wrapper that exits zero without writing a report.
- `src/wgsextract_cli/commands/reads/_merge.py:395` The staged merge can pass read-group validation when samtools view fails. — trigger: During reads merge, let a staged BAM data block become unreadable while the header, index and EOF remain intact.
- `src/wgsextract_cli/commands/reads/_yfull.py:87` A supported mixed reference can be exported as CHM13 v2.0 without realignment. — trigger: Use reads extract with --t2t on a CHM13v11Y alignment containing chrY reads.
- `src/wgsextract_cli/commands/reads/fastq_sets.py:73` Merging an unterminated FASTQ tail joins two records on one line. — trigger: Merge two single-end lanes without interleaving when the first ends with a complete quality line but no final newline.
- `src/wgsextract_cli/commands/reads/fastq_sets.py:310` The unknown-run sentinel can silently combine two kinds of reads. — trigger: Split by run only with flowcells unknown and OTHER plus an unrecognized read header.
- `src/wgsextract_cli/commands/report/hirisplex.py:424` A stale VCF index can bypass repair and make every marker missing. — trigger: Run HIrisPlex-S on an hg38 VCF containing a panel call with a readable older index listing only a non-panel contig.
- `src/wgsextract_cli/commands/vcf/filter_trio.py:385` A failed rerun can destroy an existing trio result or leave it unindexed. — trigger: Rerun vcf trio over an existing output and let the disk fill after bcftools opens the final destination.
- `src/wgsextract_cli/commands/vcf/index_files.py:162` Index publication does not verify its source VCF is unchanged. — trigger: Replace the source BGZF VCF while vcf index is constructing offsets from the original open file.
- `src/wgsextract_cli/commands/vcf/merge.py:150` Contig spelling conflicts go undetected when a standard name has no length. — trigger: Merge same-sample indexed VCFs declaring chr1 with a length and 1 without a length.
- `src/wgsextract_cli/commands/vcf/repair.py:583` Delly repair can publish a file without the promised index. — trigger: Rerun Delly repair over an existing indexed result using unsorted calls that reheader accepts but tabix rejects.
- `src/wgsextract_cli/commands/workflow/_results.py:112` INFO detection silently misses declarations with ID after other attributes. — trigger: Analyze a small-variant VCF whose GNOMAD_AF declaration has Number and Type before ID and whose available annotation step adds only a non-filter tag such as CADD.
- `src/wgsextract_cli/commands/workflow/run.py:394` Duplicate sample names share a journal and output folder. — trigger: Analyze a batch with sample2 on row one and a blank name on row two using different inputs with the same basename.
- `src/wgsextract_cli/core/_acmg_data_tools.py:121` A resumed gnomAD response is not checked for its starting offset. — trigger: During a gnomAD build without a published MD5, a retry receives a 206 for an earlier range of the same remaining byte count, such as a repeated record-aligned BGZF block.
- `src/wgsextract_cli/core/_ystr_ftdna_csv.py:548` Recognized additional family copies are silently lost without an expected copy. — trigger: Import an FTDNA CSV with columns DYS393,DYS385c and values 13,15 but no DYS385 family cell or expected copies.
- `src/wgsextract_cli/core/acmg_manifest.py:17` A wrong-shaped ACMG manifest is treated as an absent manifest and can be overwritten. — trigger: Run data get acmg-data with a non-object JSON manifest and let the first rebuild step complete.
- `src/wgsextract_cli/core/alignment/metrics.py:195` A real one-base SAM sequence is treated as an absent sequence. — trigger: Inspect a BAM with primary sequences A and AAA and valid matching CIGARs.
- `src/wgsextract_cli/core/alignment/read_counts.py:67` SAM consumers cannot distinguish a failed samtools process from successful EOF. — trigger: Realign a BAM with 10000 initial paired records and unplaced single-end reads where a broken index makes samtools view of * fail but sequential decoding works.
- `src/wgsextract_cli/core/atomic_output.py:154` A failed index publish can leave the old primary replaced on volumes without hard links. — trigger: Staged alignment replaces an existing BAM on a filesystem with file IDs but no hard links, then index publication fails.
- `src/wgsextract_cli/core/atomic_output.py:621` New CSI and TBI companions miss the source-mode inheritance used for other indexes. — trigger: On POSIX, publish an annotation chain over a 0600 VCF with no existing index and a newly generated 0644 TBI in a shared directory.
- `src/wgsextract_cli/core/calling_reference.py:135` Exact chrY-length evidence is skipped when checking a known alignment assembly. — trigger: Run VEP with explicit GRCh37 on a chrY-only GRCh38 alignment and matching chrY-only FASTA without a recognized signature or assembly tag.
- `src/wgsextract_cli/core/clinical_evidence.py:105` MNV component subtraction can mix phased calls from different phase sets. — trigger: Generate a personal report with a pathogenic 1|0 MNV listing an SNV in PS 10 and a pathogenic 1|0 call for the same SNV and gene in PS 20.
- `src/wgsextract_cli/core/config.py:916` Issue-report path redaction omits the private working-copy cache path. — trigger: Build an issue report whose log mentions only a distinctive basename from [storage].working_copy_dir.
- `src/wgsextract_cli/core/data_catalog.py:801` Fetch failures expose unredacted custom catalog URLs — trigger: Opt into catalog refresh with a signed HTTPS --url and let the request time out.
- `src/wgsextract_cli/core/dev_download_cache.py:156` Reading the umask briefly changes permissions for all process threads — trigger: During the first cached download publication under umask 077, another thread creates a regular file while process_umask sets 022.
- `src/wgsextract_cli/core/exon_callability.py:209` Reversed limitation coordinates corrupt base accounting. — trigger: Supply health callability --exons with a callable CDS spanning 10–30 and limitation dup:20-15.
- `src/wgsextract_cli/core/exon_callability.py:422` The right flank can extend beyond the end of a contig. — trigger: Use matching custom model and evidence contigs of length 100, a CDS ending at 100 and flank 2.
- `src/wgsextract_cli/core/gene_lists.py:284` Case variants can produce separate records for the same symbol. — trigger: Use a custom report TSV with BRCA1 and brca1 on different intervals and perform a named lookup.
- `src/wgsextract_cli/core/gene_summary.py:467` Rounded coverage can mark an incompletely callable exon as complete. — trigger: Run lookup gene on a 25,000-base exon with one position below the depth threshold.
- `src/wgsextract_cli/core/gnomad_sv.py:428` A completion stamp authenticates the source identifier, not the derived part accepted on resume. — trigger: Resume gnomAD SV installation after a completed part loses data but remains valid BGZF with its original source stamp.
- `src/wgsextract_cli/core/issue_report/__init__.py:300` The redactor passed to the default title is never used, so that title skips redaction. — trigger: A report uses --run with a result manifest containing a sample path in command and no title override.
- `src/wgsextract_cli/core/issue_report/redaction.py:295` Package-path exception can retain arbitrary private path components — trigger: Build an issue report with a quoted log path under an unrelated wgsextract_cli directory followed by a private project name unknown to the redactor.
- `src/wgsextract_cli/core/lookup/cfasta_lookup.py:263` Consensus lookup uses alleles from a wrong-build reference if contig names match — trigger: A consensus lookup uses an unqualified site and an indexed reference from a different build with a shared contig name and a different base.
- `src/wgsextract_cli/core/lookup/genotypes.py:517` Fallback gVCF calls use the VCF's caller and mapping-quality metadata — trigger: Look up an absent FreeBayes VCF site recovered from a compatible GATK gVCF with low QD.
- `src/wgsextract_cli/core/microarray/aadr.py:329` Concurrent exports targeting one prefix share and delete each other's staging files. — trigger: Two independent microarray exports use the same output directory, base name and AADR panel concurrently.
- `src/wgsextract_cli/core/microarray/raw_liftover.py:200` Liftover corrupts literal double quotes in valid CSV fields. — trigger: Lift a valid CSV marker with a doubled embedded quotation mark in its ID.
- `src/wgsextract_cli/core/mt_closest_vcf.py:104` Out-of-range AF/VAF values are accepted as homoplasmic evidence — trigger: Run mtDNA closest matching on a passing 0/1 record with AF 1.2, AD 50,50 and DP 100.
- `src/wgsextract_cli/core/mt_heteroplasmy.py:184` A partially missing genotype is treated as an ALT call — trigger: Load saved mutserve evidence with a PASS ./1 genotype, AF 0.99, DP 100 and matching read evidence at a reviewed site.
- `src/wgsextract_cli/core/mygenomes/outputs.py:166` Recording metrics can relabel a lab original as generated. — trigger: Inspect records metrics on an uncatalogued lab BAM inside an older non-created genome folder.
- `src/wgsextract_cli/core/mygenomes/plan.py:594` Removal deletes files in directories its safety checks skip. — trigger: An otherwise empty genome folder contains an uncatalogued lab report under .archive.
- `src/wgsextract_cli/core/personal_report/acmg_calls.py:211` ACMG report exposes phase-set values on unphased calls. — trigger: Generate an ACMG report for a carried pathogenic variant with GT:PS equal to 0/1:100.
- `src/wgsextract_cli/core/personal_report/genotyping.py:66` The gene summary counts an unresolved Cyrius call as resolved. — trigger: Report a standalone CYP2D6 PASS call with a nonempty diplotype and unresolved Cyrius call status.
- `src/wgsextract_cli/core/personal_report/variant_sections.py:291` An unavailable SV frequency table is reported as zero carried variants. — trigger: Delete the SV frequencies TSV after an annotation with rare carried variants and regenerate the report.
- `src/wgsextract_cli/core/raw/cfasta_evidence.py:246` Consensus FASTA extraction emits literal '=' for deletion-plus-insertion anchors. — trigger: Extract an MT consensus from A=C with a homozygous T insertion anchored at position 2.
- `src/wgsextract_cli/core/raw/cfasta_evidence.py:279` A missing contig can publish an empty file before raising. — trigger: Run consensus mt on a chr1-only cFASTA with an existing derived MT FASTA destination.
- `src/wgsextract_cli/core/raw/cfasta_info.py:585` Sex statistics may count PAR sequence even when final analysis recognizes the build. — trigger: Detail-inspect an unindexed GRCh38 X then Y without build or length tags, with one PAR heterozygote, 1000 non-PAR X calls and an all-N Y.
- `src/wgsextract_cli/core/raw/cfasta_phase.py:72` Indexing a FASTA can change inferred sex and resulting phase mode. — trigger: Phase a proband with X and an unrecognized 60000-base Y containing 50000 Ns then 10000 As, before and after indexing.
- `src/wgsextract_cli/core/raw/cfasta_phase.py:757` A failed paternal output still triggers publication of the maternal output. — trigger: Let paternal bgzip fail on close during consensus phase while the maternal compressor succeeds.
- `src/wgsextract_cli/core/raw/cfasta_targets.py:147` A deletion-plus-insertion anchor is missed by deletion lookahead. — trigger: Generate chip targets for a reference-matching A immediately followed by a deletion with insertion anchor (=).
- `src/wgsextract_cli/core/raw/gvcf_to_hfasta.py:579` A same-length reference can contradict the source contig's known checksum. — trigger: Extract haploid MT with ALT policy at R using an explicit same-length G reference despite a source M5 for an A reference.
- `src/wgsextract_cli/core/raw/segment_match.py:389` Regional comparisons can report segments beyond the region actually compared. — trigger: Compare matching chr1:9999-10002 on a 100 kb chromosome with no map and --min-cm 0.02.
- `src/wgsextract_cli/core/ref_library/ncount.py:88` Publishing the two N-count sidecars can leave a mixed-generation result on failure. — trigger: Recount Ns over an existing output pair while the nbin destination is locked against replacement but ncnt is writable.
- `src/wgsextract_cli/core/ref_library/ncount.py:110` A FASTA description containing '>' can become a fake sequence at a chunk boundary. — trigger: Count Ns in a FASTA whose description contains a second > before a read boundary and whose newline follows that boundary.
- `src/wgsextract_cli/core/ref_library/segmented.py:152` Last-Modified is treated as strong too early for an HTTP client. — trigger: Resume an unpinned download behind a proxy whose Date clock is two seconds ahead of the file server when two equal-size revisions share a Last-Modified second and no ETag.
- `src/wgsextract_cli/core/roh_af.py:155` A declared population build can mask contradictory contig lengths. — trigger: Run ancestry roh on hg38 with --af-build hg38 and an INFO/AF VCF declaring hg19 chr1 and hg38 chr2 lengths.
- `src/wgsextract_cli/core/roh_regions.py:123` Later build declarations can silently replace conflicting earlier ones. — trigger: Give ancestry roh an imprinted-regions BED with an hg19 track and interval followed by an hg38 track and interval for an hg38 sample.
- `src/wgsextract_cli/core/run_delta.py:119` Repeated evidence labels can hide conflicting builds. — trigger: Use report diff on an hg38 report and a saved report with hg19 followed by hg38 overview build facts and no other contradictory labels.
- `src/wgsextract_cli/core/run_delta.py:488` A section with gene statuses but no findings skips gene interpretation comparison. — trigger: Compare two saved report make manifests with matching ok ClinVar source statuses, empty findings and different statuses for the same gene.
- `src/wgsextract_cli/core/sample_ploidy.py:359` Detected female samples inherit the wrong default from some custom ploidy tables. — trigger: Call chrY for a female BAM with a custom ploidy file introducing F 0 before M 1 on the same interval.
- `src/wgsextract_cli/core/sample_ploidy.py:169` Female-only ploidy rules are declared sex-independent. — trigger: Call chrY for an unknown-sex BAM with a custom chrY 1 100 F 0 rule and a general * * * * 2 default.
- `src/wgsextract_cli/core/step_hygiene.py:16` Output names with glob metacharacters are not matched literally during cleanup. — trigger: Start workflow discovery for sample[1].vcf with a staged significant_snp-indel_sample1.vcf.gz output beside the intended bracketed output.
- `src/wgsextract_cli/core/tabix_sites.py:414` Invalid BGZF diagnostic includes the unredacted source URL — trigger: During remote ACMG site retrieval, let a public source redirect HEAD to a signed URL and return a damaged BGZF block at an indexed offset.
- `src/wgsextract_cli/core/variant_confidence.py:423` Per-ALT findings copy unsliced ClinVar significance — trigger: Run workflow discovery on a multiallelic record retaining Number=A CLNSIG=Benign,Pathogenic, ALT=C,G and GT=0/1 through an annotation chain without ClinVar splitting.
- `src/wgsextract_cli/core/variant_scores.py:211` Non-finite score input blocks valid fallback annotations — trigger: Export a VCF allele carrying INFO/GERP=NaN and a matching FV_GERP score of 3.1.
- `src/wgsextract_cli/core/wes_regions.py:213` Display rounding changes the WES classification at the thresholds. — trigger: Inspect an uncached indexed short-read alignment at 1x genome-wide depth with 9.999x measured over the exome targets.
- `src/wgsextract_cli/core/ybrowse.py:254` A changed user-supplied snapshot can be recorded under the wrong source identity. — trigger: Replace a local --snapshot A with B during compress_resource, before prepare_snapshot reopens the path for hashing.
- `src/wgsextract_cli/server/library_suggest.py:133` The Windows suggestion cache can reuse evidence after a file changes. — trigger: On Windows edit enough panel genotypes outside the three sampled blocks of a cached candidate VCF to change its match, retaining size, creation time and mtime.
- `tests/test_ref_library_contig_selection.py:419` The regression exercises signature and header together, not either alone. — trigger: Run inspect with an hg19 chromosome 1 header containing an @CO MD5: followed by 32 zeros and only an indexed hs38 default in the reference library.
- `uninstall.sh:354` One environment's metadata can mark unverified sibling environments as owned. — trigger: Uninstall with detached environments linked to a project containing one matching default environment and a sibling lacking conda-meta/pixi.
