//go:build !windows

package library

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestRootDiagnosticBecomesMissing(t *testing.T) {
	for _, reason := range []string{"link", "unreadable"} {
		t.Run(reason, func(t *testing.T) {
			base := realTempDir(t)
			root := filepath.Join(base, "failed")
			if reason == "link" {
				if err := os.Symlink(filepath.Join(base, "target"), root); err != nil {
					t.Fatal(err)
				}
			} else {
				if err := os.Mkdir(root, 0000); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = os.Chmod(root, 0700) })
			}
			svc := NewService(Options{AllowedRoots: []string{root}})
			useSettledObservationClock(svc)
			t.Cleanup(func() { _ = svc.Close() })
			first, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(first.RootDiagnostics) != 1 || first.RootDiagnostics[0].Reason != reason {
				t.Fatalf("initial: %+v %v", first, err)
			}
			if reason == "unreadable" && svc.cache.published != nil {
				t.Fatal("published a snapshot after an allowed root could not be opened")
			}
			if err := os.Remove(root); err != nil {
				t.Fatal(err)
			}
			next, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(next.RootDiagnostics) != 1 || next.RootDiagnostics[0].Reason != "missing" || next.RootDiagnostics[0].SuggestedFolder != "" {
				t.Fatalf("after removal: %+v %v", next.RootDiagnostics, err)
			}
		})
	}
}

func TestStaleLibraryOmitsRootDiagnostics(t *testing.T) {
	svc := NewService(Options{AllowedRoots: []string{filepath.Join(realTempDir(t), "missing")}})
	t.Cleanup(func() { _ = svc.Close() })
	_, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	snapshot, stale, err := svc.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true)
	if err != nil || !stale || len(snapshot.RootDiagnostics) != 0 {
		t.Fatalf("stale=%v diagnostics=%v err=%v", stale, snapshot.RootDiagnostics, err)
	}
}

func TestUncreatedWorkspaceDoesNotHideLinkOrUnreadable(t *testing.T) {
	for _, reason := range []string{"link", "unreadable"} {
		t.Run(reason, func(t *testing.T) {
			workspace := realTempDir(t)
			root := filepath.Join(workspace, "mygenomes")
			if reason == "link" {
				if err := os.Symlink(filepath.Join(workspace, "absent"), root); err != nil {
					t.Fatal(err)
				}
			} else {
				if err := os.Mkdir(root, 0000); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = os.Chmod(root, 0700) })
			}
			svc := NewService(Options{WorkspaceDir: workspace, MyGenomesRoot: root, AllowedRoots: []string{root}})
			t.Cleanup(func() { _ = svc.Close() })
			snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(snap.RootDiagnostics) != 1 || snap.RootDiagnostics[0].Reason != reason {
				t.Fatalf("suppressed nonmissing default: %+v %v", snap, err)
			}
		})
	}
}

func TestUncreatedWorkspaceDiagnosticTracksWorkspaceExistence(t *testing.T) {
	base := realTempDir(t)
	workspace := filepath.Join(base, "workspace")
	root := filepath.Join(workspace, "mygenomes")
	svc := NewService(Options{WorkspaceDir: workspace, MyGenomesRoot: root, AllowedRoots: []string{root}})
	useSettledObservationClock(svc)
	t.Cleanup(func() { _ = svc.Close() })
	check := func(wantDiagnostic bool) {
		t.Helper()
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
		if err != nil || (len(snap.RootDiagnostics) > 0) != wantDiagnostic {
			t.Fatalf("diagnostics=%v want present %v err=%v", snap.RootDiagnostics, wantDiagnostic, err)
		}
	}
	check(true)
	if err := os.Mkdir(workspace, 0700); err != nil {
		t.Fatal(err)
	}
	check(false)
	if err := os.Remove(workspace); err != nil {
		t.Fatal(err)
	}
	check(true)
}
