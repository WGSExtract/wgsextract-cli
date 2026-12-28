(AI): 11 high-severity bugs in Go daemon jobs, library and sessions, found by the slop audit (#3141) and confirmed by an adversarial pass with a concrete trigger. Fix each one and add a regression test that fails before the fix.

1. `daemon/internal/auth/sessions.go:303` Fail-closed reload clears sessions but can leave their active streams uncanceled.
   - Trigger: Desktop status refresh encounters an unreadable session store while a stream is open.
   - Impact: ListSessions clears the session map but returns no cancellations, leaving existing streams active despite the failed refresh.
2. `daemon/internal/jobs/manager.go:1909` Close can report success with terminal records still unsaved.
   - Trigger: The last worker's terminal write fails transiently after its running state was persisted and no later job triggers a retry before Close.
   - Impact: Close returns success without flushing unsaved records, losing the completed result and allowing restart to recover it as interrupted.
3. `daemon/internal/jobs/record.go:1376` The remote basename fallback is not separator-independent.
   - Trigger: A Unix daemon projects a saved Windows directory output ending in a backslash into a remote job result.
   - Impact: The host-specific basename fallback retains private parent directories in the projected name.
4. `daemon/internal/library/mygenomes.go:1577` A dataless policy setup failure reports an absent registry.
   - Trigger: A macOS library snapshot cannot establish the thread policy before reading a configured registry.
   - Impact: The zero result means absent rather than unreadable, so a remote snapshot misses the visibility-policy error.
5. `daemon/internal/library/mygenomes.go:2163` Reader and writer disagree on upgrading a workspace with no schema.
   - Trigger: Edit a folder override in a schema-less workspace with a matching file fingerprint and current detector version but obsolete recorded build.
   - Impact: Writing the current schema activates previously ignored detected facts, so the next scan can display an incorrect genome build.
6. `daemon/internal/library/mygenomes.go:2534` The grouped migration can discard a removal that the catalog could not save.
   - Trigger: Start with a removed catalog person and a valid legacy assignment while the catalog is readable but not writable and the registry is writable.
   - Impact: The grouped migration deletes the removal record and assignment after the catalog write fails, permanently losing the tombstone and making the person visible again.
7. `daemon/internal/library/scanner.go:1193` The fast resolver can serve stale registry-alias metadata.
   - Trigger: Cache a catalog-excluded file made visible by a registry assignment through a link in an unscanned browse sibling, then remove just the link.
   - Impact: The fast file route still resolves the previously visible file because it checks the target but not the alias, whereas full validation would restore the exclusion.
8. `daemon/internal/runner/test_bundle.go:641` A single report/log destination corrupts output while still returning success
   - Trigger: Run a passing test-bundle plan with --report and --log naming the same file.
   - Impact: The JSON write truncates the log and the final log records corrupt the report despite exit zero.
9. `daemon/internal/runner/uninstall_bundle.go:132` Failed settings migration can still delete the legacy copy
   - Trigger: RunBundleUninstall, even in PrintWorkspace mode, cannot copy legacy settings into an unwritable destination and finds no workspace or legacy path references.
   - Impact: Migration deletes the legacy directory before manifest validation, losing the only settings copy.
10. `daemon/internal/runner/workspace.go:338` Marking copied scripts executable can change permissions outside the workspace.
   - Trigger: A POSIX directory bundle copied into a managed workspace includes a .sh symlink to an existing user-owned file.
   - Impact: The executable-marking pass changes the target permissions rather than just those of the managed copy.
11. `daemon/internal/server/artifact_save.go:338` The no-overwrite fallback can overwrite a concurrently created destination.
   - Trigger: On a filesystem without hard-link support another application creates the browser save destination after the fallback existence check.
   - Impact: The replacing rename can discard that application’s file despite the no-overwrite promise.