(AI): 15 high-severity bugs in build and qualification scripts (part 1), found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `gui/app/web/src/client/gene-page.ts:260` An old gene fix response can write into a replacement bundle's client state.
   - Trigger: Close the gene pane while a successful fix response is delayed, switch bundles, then deliver the old response.
   - Impact: The detached form still has its VCF input and the callback writes the previous sample path into the new bundle before any reload generation check.
2. `gui/examples/WGSExtract/scripts/windows/wgsextract-msys2.ps1:31` Failed ACL application is not retried on an owned folder
   - Trigger: Run legacy Windows setup in the SID-based folder, fail icacls after directory creation, then retry.
   - Impact: The existing-directory return skips access restriction on retry, allowing setup to proceed under inherited permissions.
3. `gui/scripts/dev.py:179` Signing autosetup silently drops recognized packaging configuration.
   - Trigger: Run signing autosetup on a developer config containing packaging.app_version with no version environment override.
   - Impact: The rewrite permanently drops the saved setting and embedded branding loses the configured version.
4. `gui/scripts/validate-windows-tauri-lifecycle.ps1:155` Task access reconciliation can discard an intended access removal.
   - Trigger: Run elevated broker maintenance on a matching existing task with both the legacy Users and desired individual access entries.
   - Impact: The early return discards the in-memory removal and leaves broader task run access than intended.
5. `gui/tools/localization/locale_linter/rules.py:249` Hash refresh can rewrite a line inside a target-only multiline string
   - Trigger: Run hash refresh with a source title and a target-only triple-quoted description containing a literal title = "Bonjour" # i18n-source-hash:deadbeef line.
   - Impact: The updater skips the unknown opening key before tracking multiline state and overwrites literal translation content as if it were metadata.
6. `packaging/wgse-clair3/test_streaming.py:24` Fixture preparation recursively deletes a caller-supplied path
   - Trigger: Run test_streaming.py --prepare-only with a populated directory in the Clair3 test environment.
   - Impact: prepare resolves the path and recursively removes all existing contents before creating the fixture.
7. `scripts/ancestry_reference/dense.py:136` An existing dense-counts cache overrides changed scientific inputs.
   - Trigger: Rebuild regions with populations reassigned between unchanged region names and run dense again in the same work directory.
   - Impact: The old allele counts are paired with new sample counts and a new regions digest, misrepresenting the regional frequencies.
8. `scripts/ancestry_reference/package.py:204` Python optimization silently disables scientific input validation.
   - Trigger: Run package under Python -O with a train BIM carrying an incorrect reference allele at a covered GRCh38 site.
   - Impact: The reference comparison disappears and the mismatched BIM allele is published as the reference in the panel.
9. `scripts/ancestry_reference/regions.py:557` The validator ignores the panel's pinned base digest.
   - Trigger: Validate a regions-v2 panel against a base with ref and alt exchanged on a subset of the same shared rows.
   - Impact: The unordered allele check preserves indices but flips dosages against unchanged competing frequency columns, invalidating validation metrics.
10. `scripts/benchmark_microarray_coverage.py:386` Replacing an input in place with a same-size file silently reuses old scores.
   - Trigger: Resume coverage after replacing a same-length config path with one pointing to a different target table, leaving the config file size unchanged.
   - Impact: The old run identity still matches and completed depths report stale accuracy measurements for the new configuration.
11. `scripts/benchmark_microarray_coverage.py:503` The aggregate summary includes the sample identifier.
   - Trigger: Run coverage using an identifiable truth sample name and share summary.json as the documented aggregate-only result.
   - Impact: The JSON exposes the sample name alongside its measurements even though the Markdown omits it.
12. `scripts/build_23andme_b36_template.py:89` The minimum independent-file threshold is actually a row count.
   - Trigger: Supply an otherwise qualifying build-36 v2 file containing five rows for one novel ID with --min-files 5.
   - Impact: The row total admits an unsupported marker into the generated template and duplicate votes can skew placement.
13. `scripts/build_benchmark_dataset.py:196` Reads crossing the right edge can extend beyond the mini-reference.
   - Trigger: The dataset builder selects overlapping alignments such as a 100M record on 20 starting at 10999950.
   - Impact: The rebased alignment ends at 1000050 beyond the mini-contig length of 1000001, leaving invalid alignment coordinates.
14. `scripts/build_dbsnp_common.py:213` COMMON detection does not check the same INFO tokens as output generation.
   - Trigger: Run filter on a locally indexed input with INFO `COMMON;RS=9999;VC=SNV` for an ID outside the old bitmap.
   - Impact: The substring test requires a preceding semicolon and silently drops this common variant from the subset.
15. `scripts/build_microarray_ref_bases.py:96` A broad fallback silently generates incomplete or uncorrected reference-base tables.
   - Trigger: Pass a recognized delta body with a bad operation and a unique insertion requiring a position correction via --templates.
   - Impact: The fallback discards the decoder error and uses raw insertion coordinates without corrections, so the round-trip count can validate the wrong loci.