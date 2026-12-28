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
	if result["refresh_required"] != true || result["version"] != nil {
		t.Fatalf("expected saved receipt without fresh version: %s", raw)
	}
	svc.opts.IsOnlineOnlyPath = nil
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
	if !receipt.RefreshRequired || receipt.Version != "" || len(receipt.Deleted) != 1 || receipt.Deleted[0] != output {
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
	if !interrupted || !receipt.RefreshRequired || receipt.Version != "" {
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
