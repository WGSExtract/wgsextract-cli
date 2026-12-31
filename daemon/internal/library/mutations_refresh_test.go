package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestEditPersonSavedWhenRefreshCancelled(t *testing.T) {
	ctx := context.Background()
	svc, _, state, _ := newMutationTestFixture(t, false, false)
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Before"})
	if err != nil {
		t.Fatal(err)
	}
	registry := filepath.Join(state, "library.json")
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	editCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	// Cancel the real inventory walk only after the guarded registry write.
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, _ string) (bool, error) {
		current, readErr := os.ReadFile(registry)
		if readErr != nil {
			t.Fatal(readErr)
		}
		if string(current) != string(before) {
			cancel()
		}
		return false, nil
	}
	receipt, err := svc.EditPerson(editCtx, created.PersonID, EditPersonRequest{Version: created.Version, Name: "After"})
	after, readErr := os.ReadFile(registry)
	if readErr != nil {
		t.Fatal(readErr)
	}
	var saved RegistryFile
	if err := json.Unmarshal(after, &saved); err != nil {
		t.Fatal(err)
	}
	if saved.People[created.PersonID].Name != "After" {
		t.Fatalf("edit not durable: %s", after)
	}
	if err != nil {
		t.Fatalf("saved edit reported as failure: %v", err)
	}
	raw, err := json.Marshal(receipt)
	if err != nil {
		t.Fatal(err)
	}
	var result map[string]any
	if err := json.Unmarshal(raw, &result); err != nil {
		t.Fatal(err)
	}
	if result["refresh_required"] != true || result["version"] != created.Version {
		t.Fatalf("expected saved receipt with stale reviewed version: %s", raw)
	}
	svc.opts.IsOnlineOnlyPath = nil
	if _, err := svc.EditPerson(ctx, created.PersonID, EditPersonRequest{Version: receipt.Version, Name: "Replay"}); err == nil {
		t.Fatal("stale saved receipt allowed another edit")
	} else if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
		t.Fatalf("expected version conflict: %v", err)
	}
	opts, _ := svc.snapshotConfigWithGen()
	restarted := NewService(opts)
	fresh, err := restarted.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.People) != 1 || fresh.People[0].Name != "After" {
		t.Fatalf("restart lost edit: %+v", fresh.People)
	}
	if fresh.Version == created.Version {
		t.Fatal("refresh reused old version")
	}
	cancelled, stop := context.WithCancel(ctx)
	stop()
	if res, err := restarted.EditPerson(cancelled, created.PersonID, EditPersonRequest{Version: fresh.Version, Name: "Not saved"}); err == nil || res != nil {
		t.Fatalf("pre-commit cancellation succeeded: %+v, %v", res, err)
	}
	unchanged, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if string(unchanged) != string(after) {
		t.Fatal("refresh or failed edit rewrote registry")
	}
}

func TestRemovePersonSavedReceiptRetainsDeletedOutputs(t *testing.T) {
	ctx := context.Background()
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Bob"})
	if err != nil {
		t.Fatal(err)
	}
	output := filepath.Join(root, "Bob", "wgse", "bob_sorted.bam")
	if err := os.MkdirAll(filepath.Dir(output), 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, output, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	preview, err := svc.PreviewRemovableOutputs(ctx, created.PersonID)
	if err != nil {
		t.Fatal(err)
	}
	if len(preview.Files) != 1 {
		t.Fatalf("expected removable BAM: %+v", preview)
	}
	registry := filepath.Join(state, "library.json")
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	editCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, _ string) (bool, error) {
		current, err := os.ReadFile(registry)
		if err != nil {
			t.Fatal(err)
		}
		if string(current) != string(before) {
			cancel()
		}
		return false, nil
	}
	receipt, err := svc.RemovePerson(editCtx, created.PersonID, RemovePersonRequest{
		Version: preview.Version, Confirmed: true, DeleteOutputs: true, DeleteFileIDs: []string{PathID(output)},
	})
	if err != nil {
		t.Fatalf("committed removal reported as failure: %v", err)
	}
	if !receipt.RefreshRequired || receipt.Version == "" || len(receipt.Deleted) != 1 || receipt.Deleted[0] != output {
		t.Fatalf("missing committed details: %+v", receipt)
	}
	if _, err := os.Stat(output); !os.IsNotExist(err) {
		t.Fatalf("output not deleted: %v", err)
	}
	svc.opts.IsOnlineOnlyPath = nil
	opts, _ := svc.snapshotConfigWithGen()
	fresh, err := NewService(opts).Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.People) != 0 {
		t.Fatalf("removed person reappeared: %+v", fresh.People)
	}
}

func TestEditPersonSavedWhenRegistryRefreshUnreadable(t *testing.T) {
	ctx := context.Background()
	svc, _, state, _ := newMutationTestFixture(t, false, false)
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Before"})
	if err != nil {
		t.Fatal(err)
	}
	registry := filepath.Join(state, "library.json")
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	savedPath := registry + ".saved"
	interrupted := false
	// Keep the committed bytes intact while a real non-regular file blocks the
	// post-write registry read. The callback never returns a fabricated error.
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		if path != registry || interrupted {
			return false, nil
		}
		current, err := os.ReadFile(registry)
		if err != nil {
			t.Fatal(err)
		}
		if string(current) != string(before) {
			if err := os.Rename(registry, savedPath); err != nil {
				t.Fatal(err)
			}
			if err := os.Mkdir(registry, 0o700); err != nil {
				t.Fatal(err)
			}
			interrupted = true
		}
		return false, nil
	}
	receipt, err := svc.EditPerson(ctx, created.PersonID, EditPersonRequest{Version: created.Version, Name: "After"})
	if err != nil {
		t.Fatalf("saved edit reported as failure: %v", err)
	}
	if !interrupted || !receipt.RefreshRequired || receipt.Version == "" {
		t.Fatalf("expected refresh-required receipt: %+v", receipt)
	}
	if err := os.Remove(registry); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(savedPath, registry); err != nil {
		t.Fatal(err)
	}
	svc.opts.IsOnlineOnlyPath = nil
	opts, _ := svc.snapshotConfigWithGen()
	fresh, err := NewService(opts).Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.People) != 1 || fresh.People[0].Name != "After" {
		t.Fatalf("saved edit lost after restart: %+v", fresh.People)
	}
}

func TestDeleteOutputsSavedReceiptRetainsDeletedOutputs(t *testing.T) {
	ctx := context.Background()
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Bob"})
	if err != nil {
		t.Fatal(err)
	}
	output := filepath.Join(root, "Bob", "wgse", "bob_sorted.bam")
	if err := os.MkdirAll(filepath.Dir(output), 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, output, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	preview, err := svc.PreviewRemovableOutputs(ctx, created.PersonID)
	if err != nil {
		t.Fatal(err)
	}
	if len(preview.Files) != 1 {
		t.Fatalf("expected removable BAM: %+v", preview)
	}
	registry := filepath.Join(state, "library.json")
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	editCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, _ string) (bool, error) {
		current, err := os.ReadFile(registry)
		if err != nil {
			t.Fatal(err)
		}
		if string(current) != string(before) {
			cancel()
		}
		return false, nil
	}
	receipt, err := svc.DeleteOutputs(editCtx, DeleteOutputsRequest{
		Version: preview.Version, Confirmed: true, PersonID: created.PersonID, FileIDs: []string{PathID(output)},
	})
	if err != nil {
		t.Fatalf("committed removal reported as failure: %v", err)
	}
	if !receipt.RefreshRequired || receipt.Version == "" || len(receipt.Deleted) != 1 || receipt.Deleted[0] != output {
		t.Fatalf("missing committed details: %+v", receipt)
	}
	if _, err := os.Stat(output); !os.IsNotExist(err) {
		t.Fatalf("output not deleted: %v", err)
	}
	svc.opts.IsOnlineOnlyPath = nil
	opts, _ := svc.snapshotConfigWithGen()
	fresh, err := NewService(opts).Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.People) != 1 || len(fresh.People[0].Files) != 0 {
		t.Fatalf("removed person reappeared: %+v", fresh.People)
	}
}

func TestExternalMutationSavedWhenRefreshCancelled(t *testing.T) {
	svc, root, _, _ := newMutationTestFixture(t, true, false)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	receipt, err := svc.RunExternalMutation(ctx, snapshotVersionForExternalMutation(t, svc), SnapshotOptions{}, func(_ ExternalMutationContext) error {
		writeFile(t, filepath.Join(root, "Saved", GenomeConfigFileName), []byte("[entry]\nname = \"Saved\"\nkind = \"genome\"\n"))
		cancel()
		return nil
	})
	if err != nil {
		t.Fatalf("saved external mutation reported as failure: %v", err)
	}
	if receipt == nil || !receipt.RefreshRequired || receipt.Version == "" {
		t.Fatalf("missing saved receipt: %+v", receipt)
	}
}

func TestSavedReceiptRejectsFollowingDelete(t *testing.T) {
	ctx := context.Background()
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	output := filepath.Join(root, "Bob", "wgse", "bob_sorted.bam")
	writeFile(t, output, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected Bob: %+v", snap.People)
	}
	// A non-regular cache target makes both rewrite and fallback unlink fail on
	// Linux and Windows, without mocking the invalidation error.
	svc.opts.CacheDir = filepath.Join(state, "cache")
	blocked := filepath.Join(svc.opts.CacheDir, DiskCacheFilename)
	fired := false
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		if !fired && filepath.Base(path) == ".library.json.lock" {
			if _, err := os.Stat(filepath.Join(state, "library.json")); err == nil {
				fired = true
				if err := os.Remove(blocked); err != nil && !os.IsNotExist(err) {
					t.Fatal(err)
				}
				if err := os.MkdirAll(blocked, 0o700); err != nil {
					t.Fatal(err)
				}
			}
		}
		return false, nil
	}
	receipt, err := svc.EditPerson(ctx, snap.People[0].ID, EditPersonRequest{Version: snap.Version, Name: "Saved Bob"})
	if err != nil || receipt == nil || !receipt.RefreshRequired || receipt.Version != snap.Version {
		t.Fatalf("missing saved receipt: %+v, %v", receipt, err)
	}
	if !fired {
		t.Fatal("post-commit cache failure was not exercised")
	}
	svc.opts.IsOnlineOnlyPath = nil
	if !svc.cache.isDirty() {
		t.Fatal("failed invalidation cleared dirty state")
	}
	if err := os.Remove(blocked); err != nil {
		t.Fatal(err)
	}
	for _, operation := range []string{"edit", "delete"} {
		var err error
		if operation == "edit" {
			_, err = svc.EditPerson(ctx, snap.People[0].ID, EditPersonRequest{Version: receipt.Version, Name: "Must not save"})
		} else {
			_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{Version: receipt.Version, Confirmed: true, FileIDs: []string{PathID(output)}})
		}
		if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
			t.Fatalf("%s accepted stale version: %v", operation, err)
		}
	}
	if _, err := os.Stat(output); err != nil {
		t.Fatalf("stale delete affected output: %v", err)
	}
	opts, _ := svc.snapshotConfigWithGen()
	// The restarted service inherits CacheDir. Stop its flush timer before later policy-hook tests.
	restarted := NewService(opts)
	defer restarted.Close()
	fresh, err := restarted.Snapshot(ctx, SnapshotOptions{})
	if err != nil || len(fresh.People) != 1 || fresh.People[0].Name != "Saved Bob" {
		t.Fatalf("lost committed edit: %+v, %v", fresh, err)
	}
}

func TestRegistrationSavedWhenReplayReceiptFails(t *testing.T) {
	for _, mode := range []string{"write", "invalidation"} {
		t.Run(mode, func(t *testing.T) {
			svc, root, state, _ := newMutationTestFixture(t, false, false)
			writeFile(t, filepath.Join(root, "sample.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tG\t.\tPASS\t.\n"))
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			snap, err := svc.Snapshot(ctx, SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			selection, err := svc.ResolveGenomeSelection(ctx, PathID(root), "sample.vcf")
			if err != nil {
				t.Fatal(err)
			}
			registry := filepath.Join(state, "library.json")
			fired := false
			scannedCommittedFile := false
			svc.opts.CacheDir = filepath.Join(state, "cache")
			blocked := filepath.Join(svc.opts.CacheDir, DiskCacheFilename)
			svc.opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
				if path == filepath.Join(root, "sample.vcf") {
					saved := ReadRegistryFile(context.Background(), registry, func(context.Context, string) (bool, error) { return false, nil })
					scannedCommittedFile = saved.File != nil && len(saved.File.Assignments) == 1
				}
				if !fired && scannedCommittedFile && path == registry {
					fired = true
					if mode == "write" {
						cancel()
					} else {
						if err := os.Remove(blocked); err != nil && !os.IsNotExist(err) {
							t.Fatal(err)
						}
						if err := os.MkdirAll(blocked, 0o700); err != nil {
							t.Fatal(err)
						}
					}
				}
				return false, nil
			}
			receipt, err := svc.Register(ctx, RegisterRequest{Version: snap.Version, FileVersion: selection.FileVersion, Root: PathID(root), Path: "sample.vcf", Name: "Saved"})
			if !fired {
				t.Fatal("replay persistence failure was not exercised")
			}
			if err != nil || receipt == nil || !receipt.RefreshRequired || receipt.Version != snap.Version || receipt.PersonID == "" || receipt.FileID != PathID(filepath.Join(root, "sample.vcf")) {
				t.Fatalf("missing saved registration: %+v, %v", receipt, err)
			}
			saved := ReadRegistryFile(context.Background(), registry, func(context.Context, string) (bool, error) { return false, nil })
			if saved.File == nil || (saved.File.Registration != nil) != (mode == "invalidation") {
				t.Fatalf("failure did not occur at replay %s: %+v", mode, saved)
			}
			if mode == "invalidation" {
				if err := os.Remove(blocked); err != nil {
					t.Fatal(err)
				}
			}
			svc.opts.IsOnlineOnlyPath = nil
			opts, _ := svc.snapshotConfigWithGen()
			restarted := NewService(opts)
			defer restarted.Close()
			fresh, err := restarted.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil || len(fresh.People) != 1 || len(fresh.People[0].Files) != 1 {
				t.Fatalf("lost saved registration: %+v, %v", fresh, err)
			}
		})
	}
}

func TestExternalMutationTruncatedMergeRejectsReviewedVersion(t *testing.T) {
	svc, root, _, _ := newMutationTestFixture(t, true, false)
	svc.opts.MaxFiles = 1
	folder := filepath.Join(root, "Bob")
	catalog := filepath.Join(folder, GenomeConfigFileName)
	original := "[entry]\nname = \"Bob\"\nkind = \"genome\"\n"
	writeFile(t, catalog, []byte(original))
	bam := buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n")
	writeFile(t, filepath.Join(folder, "one.bam"), bam)
	writeFile(t, filepath.Join(folder, "two.bam"), bam)
	external := filepath.Join(realTempDir(t), "merged.bam")
	writeFile(t, external, bam)
	before, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil || !before.Truncated || len(before.People) != 1 {
		t.Fatalf("expected truncated person: %+v, %v", before, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	receipt, err := svc.RunExternalMutation(ctx, before.Version, SnapshotOptions{}, func(mctx ExternalMutationContext) error {
		if mctx.Version != before.Version {
			t.Fatalf("callback lost reviewed version: %s", mctx.Version)
		}
		writeFile(t, catalog, []byte(original+"\n[[files]]\npath = \""+filepath.ToSlash(external)+"\"\nrole = \"alignment\"\norigin = \"lab\"\n"))
		cancel()
		return nil
	})
	if err != nil || receipt == nil || !receipt.RefreshRequired || receipt.Version != before.Version {
		t.Fatalf("missing saved merge receipt: %+v, %v", receipt, err)
	}
	opts, _ := svc.snapshotConfigWithGen()
	restarted := NewService(opts)
	after, err := restarted.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if after.Version == before.Version {
		t.Fatal("committed truncated import left the reviewed version valid")
	}
	// The catalog merge must be invisible to the bounded inventory, not a change
	// to a listed person or file that happens to advance the ordinary hash.
	oldVersion, newVersion := before.Version, after.Version
	before.Version, after.Version = "", ""
	oldJSON, _ := json.Marshal(before)
	newJSON, _ := json.Marshal(after)
	if string(oldJSON) != string(newJSON) {
		t.Fatalf("fixture changed visible inventory: %s != %s", oldJSON, newJSON)
	}
	before.Version, after.Version = oldVersion, newVersion
	if _, err := restarted.EditPerson(context.Background(), before.People[0].ID, EditPersonRequest{Version: receipt.Version, Name: "Must not save"}); err == nil {
		t.Fatal("stale import version allowed an edit")
	} else if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
		t.Fatalf("expected version conflict: %v", err)
	}
	if _, err := restarted.RunExternalMutation(context.Background(), receipt.Version, SnapshotOptions{}, func(mctx ExternalMutationContext) error {
		t.Fatal("stale import receipt passed a following import guard")
		return nil
	}); err == nil {
		t.Fatal("stale import receipt accepted")
	} else if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
		t.Fatalf("expected import version conflict: %v", err)
	}

}

func TestDeleteOutputsSavedWhenRegistryCleanupCancelled(t *testing.T) {
	ctx := context.Background()
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Bob"})
	if err != nil {
		t.Fatal(err)
	}
	output := filepath.Join(root, "Bob", "wgse", "bob_sorted.bam")
	if err := os.MkdirAll(filepath.Dir(output), 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, output, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	preview, err := svc.PreviewRemovableOutputs(ctx, created.PersonID)
	if err != nil {
		t.Fatal(err)
	}
	if len(preview.Files) != 1 {
		t.Fatalf("expected removable BAM: %+v", preview)
	}
	registry := filepath.Join(state, "library.json")
	before, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	editCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		_, err := os.ReadFile(registry)
		if err != nil {
			t.Fatal(err)
		}
		_, outputErr := os.Stat(output)
		if path == registry && os.IsNotExist(outputErr) {
			cancel()
		}
		return false, nil
	}
	receipt, err := svc.DeleteOutputs(editCtx, DeleteOutputsRequest{
		Version: preview.Version, Confirmed: true, PersonID: created.PersonID, FileIDs: []string{PathID(output)},
	})
	if err != nil {
		t.Fatalf("committed removal reported as failure: %v", err)
	}
	if !receipt.RefreshRequired || receipt.Version == "" || len(receipt.Deleted) != 1 || receipt.Deleted[0] != output {
		t.Fatalf("missing committed details: %+v", receipt)
	}
	if _, err := os.Stat(output); !os.IsNotExist(err) {
		t.Fatalf("output not deleted: %v", err)
	}
	svc.opts.IsOnlineOnlyPath = nil
	opts, _ := svc.snapshotConfigWithGen()
	fresh, err := NewService(opts).Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.People) != 1 || len(fresh.People[0].Files) != 0 {
		t.Fatalf("removed person reappeared: %+v", fresh.People)
	}
	savedRegistry, err := os.ReadFile(registry)
	if err != nil || string(savedRegistry) == string(before) {
		t.Fatalf("cancellation interrupted registry cleanup after deletion: %v", err)
	}

}

func TestExternalMutationRequiresWritableRegistryBeforeCallback(t *testing.T) {
	for _, mode := range []string{"unconfigured", "non_regular"} {
		t.Run(mode, func(t *testing.T) {
			svc, _, state, _ := newMutationTestFixture(t, true, false)
			if mode == "unconfigured" {
				svc.opts.RegistryPath = ""
			} else {
				if err := os.Mkdir(filepath.Join(state, "library.json"), 0o700); err != nil {
					t.Fatal(err)
				}
			}
			callbackRan := false
			receipt, err := svc.RunExternalMutation(context.Background(), "", SnapshotOptions{}, func(ExternalMutationContext) error { callbackRan = true; return nil })
			if err == nil || receipt != nil || callbackRan {
				t.Fatalf("import ran without writable registry: %+v, %v, callback=%t", receipt, err, callbackRan)
			}
			wantCode := "library_read_only"
			if mode == "non_regular" {
				wantCode = "path_not_allowed"
			}
			if ae, ok := AsAPIError(err); !ok || ae.Code != wantCode {
				t.Fatalf("wrong registry refusal: %v", err)
			}
		})
	}
}

func TestExternalMutationFailedCallbackConsumesReviewedVersion(t *testing.T) {
	svc, _, _, _ := newMutationTestFixture(t, true, false)
	before, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	callbackErr := errUsage("Invalid import plan.")
	receipt, err := svc.RunExternalMutation(context.Background(), before.Version, SnapshotOptions{}, func(mctx ExternalMutationContext) error {
		if mctx.Version != before.Version {
			t.Fatalf("callback lost reviewed version: %s", mctx.Version)
		}
		return callbackErr
	})
	if receipt != nil || err != callbackErr {
		t.Fatalf("failed import claimed success: %+v, %v", receipt, err)
	}
	after, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil || after.Version == before.Version || len(after.People) != 0 {
		t.Fatalf("failed attempt did not consume version: %+v, %v", after, err)
	}
}

func TestExternalMutationSavedWhenPostCommitCacheInvalidationFails(t *testing.T) {
	svc, root, state, _ := newMutationTestFixture(t, true, false)
	svc.opts.CacheDir = filepath.Join(state, "cache")
	blocked := filepath.Join(svc.opts.CacheDir, DiskCacheFilename)
	receipt, err := svc.RunExternalMutation(context.Background(), snapshotVersionForExternalMutation(t, svc), SnapshotOptions{}, func(ExternalMutationContext) error {
		writeFile(t, filepath.Join(root, "Saved", GenomeConfigFileName), []byte("[entry]\nname = \"Saved\"\nkind = \"genome\"\n"))
		if err := os.Remove(blocked); err != nil && !os.IsNotExist(err) {
			t.Fatal(err)
		}
		return os.MkdirAll(blocked, 0o700)
	})
	if err != nil || receipt == nil || !receipt.RefreshRequired {
		t.Fatalf("missing saved receipt: %+v, %v", receipt, err)
	}
	if !svc.cache.isDirty() {
		t.Fatal("failed invalidation cleared dirty state")
	}
	if err := os.Remove(blocked); err != nil {
		t.Fatal(err)
	}
	opts, _ := svc.snapshotConfigWithGen()
	restarted := NewService(opts)
	defer restarted.Close()
	after, err := restarted.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil || after.Version == receipt.Version || len(after.People) != 1 {
		t.Fatalf("lost committed import: %+v, %v", after, err)
	}
}

func TestExternalMutationStaleVersionDoesNotReserveRegistry(t *testing.T) {
	svc, _, state, _ := newMutationTestFixture(t, true, false)
	before, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.CreatePerson(context.Background(), CreatePersonRequest{Version: before.Version, Name: "Current"}); err != nil {
		t.Fatal(err)
	}
	registry := filepath.Join(state, "library.json")
	saved, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := svc.RunExternalMutation(context.Background(), before.Version, SnapshotOptions{}, func(ExternalMutationContext) error {
		t.Fatal("stale import was accepted")
		return nil
	})
	if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" || receipt != nil {
		t.Fatalf("expected stale import rejection: %+v, %v", receipt, err)
	}
	after, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) != string(saved) {
		t.Fatal("stale import changed library.json")
	}
}

func snapshotVersionForExternalMutation(t *testing.T, svc *Service) string {
	t.Helper()
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	return snap.Version
}
