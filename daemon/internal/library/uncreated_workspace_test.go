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
			svc := NewService(Options{WorkspaceDir: workspace, AllowedRoots: []string{root}})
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
