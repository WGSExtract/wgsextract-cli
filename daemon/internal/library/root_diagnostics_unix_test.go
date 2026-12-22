//go:build !windows

package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestRootDiagnostics(t *testing.T) {
	base := realTempDir(t)
	healthy := filepath.Join(base, "healthy")
	writeFile(t, filepath.Join(healthy, "alice", "sample.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
	real := filepath.Join(base, "real")
	if err := os.MkdirAll(filepath.Join(real, "nested"), 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	missing := filepath.Join(base, "missing")
	unreadable := filepath.Join(base, "unreadable")
	if err := os.Mkdir(unreadable, 0000); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(unreadable, 0700) })
	svc := NewService(Options{AllowedRoots: []string{healthy, filepath.Join(link, "nested"), missing, unreadable}})
	snapshot := func(opts SnapshotOptions) map[string]any {
		t.Helper()
		snap, err := svc.Snapshot(context.Background(), opts)
		if err != nil {
			t.Fatal(err)
		}
		if len(snap.People) != 1 {
			t.Fatalf("healthy root lost: %+v", snap.People)
		}
		b, err := json.Marshal(snap)
		if err != nil {
			t.Fatal(err)
		}
		var result map[string]any
		if err := json.Unmarshal(b, &result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	got := snapshot(SnapshotOptions{IncludeUnlisted: true})
	ds, ok := got["root_diagnostics"].([]any)
	if !ok || len(ds) != 3 {
		t.Fatalf("expected link, missing and unreadable diagnostics, got %v", got["root_diagnostics"])
	}
	want := []string{"link", "missing", "unreadable"}
	for i, d := range ds {
		if d.(map[string]any)["reason"] != want[i] {
			t.Fatalf("diagnostic %d: %v", i, d)
		}
	}
	if ds[0].(map[string]any)["suggested_folder"] != filepath.Join(real, "nested") {
		t.Fatalf("linked parent target: %v", ds[0])
	}
	for _, opts := range []SnapshotOptions{{}, {RedactRemote: true}} {
		redacted := snapshot(opts)["root_diagnostics"].([]any)
		for _, d := range redacted {
			if len(d.(map[string]any)) != 1 {
				t.Fatalf("paths leaked: %v", d)
			}
		}
	}
	if err := os.Remove(link); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(link, "nested"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(missing, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(unreadable, 0700); err != nil {
		t.Fatal(err)
	}
	if got := snapshot(SnapshotOptions{IncludeUnlisted: true}); got["root_diagnostics"] != nil {
		t.Fatalf("fixed roots retained diagnostics: %v", got["root_diagnostics"])
	}
}

func TestFolderDiagnosticDoesNotReadLinkTargets(t *testing.T) {
	base := realTempDir(t)
	for _, tc := range []struct{ name, target, suggestion string }{
		{"absolute", filepath.Join(base, "nonexistent"), filepath.Join(base, "nonexistent", "child")},
		{"relative", "nonexistent", filepath.Join(base, "nonexistent", "child")},
		{"parent", "../nonexistent", filepath.Join(filepath.Dir(base), "nonexistent", "child")},
		{"network", "//server/share", ""},
		{"loop", filepath.Join(base, "loop"), filepath.Join(base, "loop", "child")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			link := filepath.Join(base, tc.name)
			if err := os.Symlink(tc.target, link); err != nil {
				t.Fatal(err)
			}
			d := diagnoseRootFailure(filepath.Join(link, "child"), os.ErrNotExist)
			if d.Reason != "link" || d.SuggestedFolder != tc.suggestion {
				t.Fatalf("got %+v", d)
			}
		})
	}
}
