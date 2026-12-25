package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestUncreatedWorkspaceRoots(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/fixtures/uncreated_workspace_roots.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name            string `json:"name"`
		Root            string `json:"root"`
		WorkspaceExists bool   `json:"workspace_exists"`
		RootExists      bool   `json:"root_exists"`
		Uncreated       bool   `json:"uncreated"`
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			base := realTempDir(t)
			workspace := filepath.Join(base, "workspace")
			root := filepath.Join(base, filepath.FromSlash(tc.Root))
			if tc.WorkspaceExists {
				if err := os.Mkdir(workspace, 0700); err != nil {
					t.Fatal(err)
				}
			}
			if tc.RootExists {
				if err := os.MkdirAll(root, 0700); err != nil {
					t.Fatal(err)
				}
			}
			svc := NewService(Options{WorkspaceDir: workspace, MyGenomesRoot: root, AllowedRoots: []string{root}})
			t.Cleanup(func() { _ = svc.Close() })
			snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			wantDiagnostic := !tc.RootExists && !tc.Uncreated
			if (len(snap.RootDiagnostics) > 0) != wantDiagnostic {
				t.Fatalf("diagnostics = %+v, want present %v", snap.RootDiagnostics, wantDiagnostic)
			}
		})
	}
}

func TestExplicitMissingRootWithinWorkspaceIsReported(t *testing.T) {
	for _, populated := range []bool{false, true} {
		name := "never-created"
		if populated {
			name = "renamed-populated"
		}
		t.Run(name, func(t *testing.T) {
			workspace := realTempDir(t)
			root := filepath.Join(workspace, "allowed")
			if populated {
				writeFile(t, filepath.Join(root, "person", "sample.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
			}
			svc := NewService(Options{WorkspaceDir: workspace, MyGenomesRoot: filepath.Join(workspace, "mygenomes"), AllowedRoots: []string{root}})
			useSettledObservationClock(svc)
			t.Cleanup(func() { _ = svc.Close() })
			if populated {
				snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
				if err != nil {
					t.Fatal(err)
				}
				if len(snap.People) != 1 || len(snap.RootDiagnostics) != 0 {
					t.Fatalf("initial library: %+v", snap)
				}
				if err := os.Rename(root, root+"-moved"); err != nil {
					t.Fatal(err)
				}
			}
			for attempt := 0; attempt < 2; attempt++ {
				snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
				if err != nil {
					t.Fatal(err)
				}
				if len(snap.RootDiagnostics) != 1 || snap.RootDiagnostics[0].Root != root || snap.RootDiagnostics[0].Reason != "missing" {
					t.Fatalf("attempt %d: diagnostics=%+v", attempt, snap.RootDiagnostics)
				}
			}
			if svc.Stats().SnapshotHits == 0 {
				t.Fatal("unchanged missing-root diagnostics should permit a cache hit")
			}
		})
	}
}
