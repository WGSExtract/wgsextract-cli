package jobs

import (
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestAcquireJobAdmissionInDirRetriesRemovedDirectory(t *testing.T) {
	for _, tc := range []struct {
		name      string
		exclusive bool
		removals  int
	}{
		{name: "job", removals: 1},
		{name: "remove", exclusive: true, removals: 1},
		{name: "retry exhausted", removals: 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "server-activity")
			opens := 0
			lease, err := acquireJobAdmissionInDir(dir, tc.exclusive, func(path string, flags int, mode os.FileMode) (*os.File, error) {
				opens++
				if opens <= tc.removals {
					// Model desktop shutdown after MkdirAll but before marker publication.
					if err := os.Remove(dir); err != nil {
						t.Fatal(err)
					}
				}
				return os.OpenFile(path, flags, mode)
			})
			defer lease.Release()
			if opens != 2 {
				t.Fatalf("marker open attempts = %d, want 2 (err=%v)", opens, err)
			}
			if tc.removals == 2 {
				var requestErr *RequestError
				if !errors.As(err, &requestErr) || requestErr.Status != http.StatusServiceUnavailable || requestErr.Code != "busy" || requestErr.Message != "Could not reserve server job activity." {
					t.Fatalf("expected reservation failure after one retry, got %v", err)
				}
				if lease != nil {
					t.Fatal("failed reservation returned a lease")
				}
				return
			}
			if err != nil {
				t.Fatalf("acquire after directory removal: %v", err)
			}
			kind := "job-"
			if tc.exclusive {
				kind = "remove-"
			}
			if !strings.HasPrefix(lease.Name(), kind) {
				t.Fatalf("lease name = %q, want prefix %q", lease.Name(), kind)
			}
			entries, err := os.ReadDir(dir)
			if err != nil || len(entries) != 1 || entries[0].Name() != lease.Name() {
				t.Fatalf("expected only the acquired marker, got %v (err=%v)", entries, err)
			}
			lease.Release()
			entries, err = os.ReadDir(dir)
			if err != nil || len(entries) != 0 {
				t.Fatalf("expected no markers after release, got %v (err=%v)", entries, err)
			}
		})
	}
}

func TestAcquireJobAdmissionInDirDoesNotRetryMarkerCollision(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "server-activity")
	opens := 0
	var markerPath string
	lease, err := acquireJobAdmissionInDir(dir, false, func(path string, flags int, mode os.FileMode) (*os.File, error) {
		opens++
		markerPath = path
		if opens == 1 {
			if err := os.WriteFile(path, []byte("existing marker"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		return os.OpenFile(path, flags, mode)
	})
	defer lease.Release()
	var requestErr *RequestError
	if !errors.As(err, &requestErr) || requestErr.Status != http.StatusServiceUnavailable || requestErr.Code != "busy" {
		t.Fatalf("expected reservation failure for existing marker, got %v", err)
	}
	if opens != 1 || lease != nil {
		t.Fatalf("collision: open attempts = %d, lease = %v; want one attempt and no lease", opens, lease)
	}
	contents, err := os.ReadFile(markerPath)
	if err != nil || string(contents) != "existing marker" {
		t.Fatalf("existing marker changed: contents=%q err=%v", contents, err)
	}
}
