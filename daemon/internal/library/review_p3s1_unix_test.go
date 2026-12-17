//go:build !windows

package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestRootAncestorAndRegistrySymlinkReplacementRefused(t *testing.T) {
	base := realTempDir(t)
	outside := realTempDir(t)

	// Sensitive outside genome that must NEVER be exposed.
	outsideBAM := filepath.Join(outside, "outside_person", "secret.bam")
	writeFile(t, outsideBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	// 1. Allowed root replaced with a symlink AFTER priming cache (no per-scan EvalSymlinks).
	rootPath := filepath.Join(base, "approved_root")
	writeFile(t, filepath.Join(rootPath, "alice", "legit.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	svc := NewService(Options{AllowedRoots: []string{rootPath}})
	s1, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("initial Snapshot: %v", err)
	}
	if len(s1.People) != 1 || s1.People[0].Name != "Alice" {
		t.Fatalf("expected Alice before swap, got %+v", s1.People)
	}

	// Replace the allowed root itself with a symlink to outside.
	if err := os.RemoveAll(rootPath); err != nil {
		t.Fatalf("remove root: %v", err)
	}
	if err := os.Symlink(outside, rootPath); err != nil {
		t.Fatalf("symlink root: %v", err)
	}

	s2, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("post-swap Snapshot: %v", err)
	}
	if len(s2.People) != 0 || len(s2.Unassigned) != 0 || len(s2.Unlisted) != 0 {
		t.Fatalf("replaced root symlink must be refused, got people=%+v unassigned=%+v", s2.People, s2.Unassigned)
	}

	// Even a brand-new Service started after the root was already replaced must refuse it.
	svcFresh := NewService(Options{AllowedRoots: []string{rootPath}})
	sFresh, err := svcFresh.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("fresh Snapshot on symlinked root: %v", err)
	}
	if len(sFresh.People) != 0 || len(sFresh.Unassigned) != 0 {
		t.Fatalf("fresh service must refuse symlinked root without EvalSymlinks, got %+v", sFresh)
	}

	// 2. Replaced ancestor directory of an allowed root must also be refused.
	ancestorDir := filepath.Join(base, "ancestor")
	nestedRoot := filepath.Join(ancestorDir, "nested_root")
	outsideNested := filepath.Join(outside, "nested_root")
	writeFile(t, filepath.Join(outsideNested, "stolen", "stolen.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
	writeFile(t, filepath.Join(nestedRoot, "bob", "ok.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

	svcAnc := NewService(Options{AllowedRoots: []string{nestedRoot}})
	sa1, err := svcAnc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil || len(sa1.People) != 1 {
		t.Fatalf("initial ancestor Snapshot: err=%v people=%+v", err, sa1.People)
	}
	if err := os.RemoveAll(ancestorDir); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, ancestorDir); err != nil {
		t.Fatal(err)
	}
	sa2, err := svcAnc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("post-ancestor-swap Snapshot: %v", err)
	}
	if len(sa2.People) != 0 || len(sa2.Unassigned) != 0 {
		t.Fatalf("replaced ancestor symlink must be refused, got %+v", sa2)
	}

	// 3. Replaced registry parent directory with a symlink must be refused as RegistryUnreadable
	// (never following symlink to an attacker's library.json, and failing closed for remote!).
	outsideRegDir := filepath.Join(outside, "fake_reg_dir")
	writeFile(t, filepath.Join(outsideRegDir, "library.json"), []byte(`{"revision":"evil","people":{},"visibility":{},"origins":{}}`))
	regParent := filepath.Join(base, "reg_parent")
	if err := os.Symlink(outsideRegDir, regParent); err != nil {
		t.Fatal(err)
	}
	regPath := filepath.Join(regParent, "library.json")
	regRes := ReadRegistryFile(context.Background(), regPath, nil)
	if regRes.Status != RegistryUnreadable {
		t.Fatalf("expected RegistryUnreadable for symlinked registry parent, got status=%v err=%v", regRes.Status, regRes.Err)
	}

	legitRoot := filepath.Join(base, "legit_with_bad_reg")
	writeFile(t, filepath.Join(legitRoot, "carol", "c.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
	svcReg := NewService(Options{
		AllowedRoots: []string{legitRoot},
		RegistryPath: regPath,
	})
	if _, err := svcReg.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true}); !errors.Is(err, ErrVisibilityPolicyUnavailable) {
		t.Fatalf("expected ErrVisibilityPolicyUnavailable when registry parent is symlinked, got %v", err)
	}
}
