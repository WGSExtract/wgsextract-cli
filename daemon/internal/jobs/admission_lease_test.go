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
			lease, err := acquireJobAdmissionInDir(dir, tc.exclusive, os.MkdirAll, func(path string, flags int, mode os.FileMode) (*os.File, error) {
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

func TestAcquireJobAdmissionInDirRetriesMkdirRace(t *testing.T) {
	for _, tc := range []struct {
		name        string
		exclusive   bool
		mkdirErrors []error
		openErrors  []error
		wantMkdirs  int
		wantOpens   int
		wantFailure bool
	}{
		{name: "job", mkdirErrors: []error{os.ErrNotExist}, wantMkdirs: 2, wantOpens: 1},
		{name: "remove", exclusive: true, mkdirErrors: []error{os.ErrNotExist}, wantMkdirs: 2, wantOpens: 1},
		{name: "mkdir retry exhausted", mkdirErrors: []error{os.ErrNotExist, os.ErrNotExist}, wantMkdirs: 2, wantFailure: true},
		{name: "mkdir then open exhausts shared retry", mkdirErrors: []error{os.ErrNotExist}, openErrors: []error{os.ErrNotExist}, wantMkdirs: 2, wantOpens: 1, wantFailure: true},
		{name: "open then mkdir exhausts shared retry", mkdirErrors: []error{nil, os.ErrNotExist}, openErrors: []error{os.ErrNotExist}, wantMkdirs: 2, wantOpens: 1, wantFailure: true},
		{name: "mkdir permission denied", mkdirErrors: []error{os.ErrPermission}, wantMkdirs: 1, wantFailure: true},
		{name: "open permission denied", openErrors: []error{os.ErrPermission}, wantMkdirs: 1, wantOpens: 1, wantFailure: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "server-activity")
			mkdirs, opens := 0, 0
			mkdirAll := func(path string, mode os.FileMode) error {
				mkdirs++
				if path != dir || mode != 0o700 {
					t.Fatalf("mkdir: path=%q mode=%#o, want %q and 0700", path, mode, dir)
				}
				if mkdirs <= len(tc.mkdirErrors) && tc.mkdirErrors[mkdirs-1] != nil {
					// Model a parent disappearing within MkdirAll, without scheduling a cleanup goroutine.
					return &os.PathError{Op: "mkdir", Path: path, Err: tc.mkdirErrors[mkdirs-1]}
				}
				return os.MkdirAll(path, mode)
			}
			openFile := func(path string, flags int, mode os.FileMode) (*os.File, error) {
				opens++
				if flags != os.O_CREATE|os.O_EXCL|os.O_WRONLY || mode != 0o600 {
					t.Fatalf("open: flags=%#x mode=%#o, want exclusive creation and 0600", flags, mode)
				}
				if opens <= len(tc.openErrors) && tc.openErrors[opens-1] != nil {
					return nil, &os.PathError{Op: "open", Path: path, Err: tc.openErrors[opens-1]}
				}
				return os.OpenFile(path, flags, mode)
			}
			lease, err := acquireJobAdmissionInDir(dir, tc.exclusive, mkdirAll, openFile)
			defer lease.Release()
			if mkdirs != tc.wantMkdirs || opens != tc.wantOpens {
				t.Fatalf("mkdir attempts = %d, open attempts = %d; want %d, %d (err=%v)", mkdirs, opens, tc.wantMkdirs, tc.wantOpens, err)
			}
			if tc.wantFailure {
				var requestErr *RequestError
				if !errors.As(err, &requestErr) || requestErr.Status != http.StatusServiceUnavailable || requestErr.Code != "busy" || requestErr.Message != "Could not reserve server job activity." {
					t.Fatalf("expected reservation failure, got %v", err)
				}
				if lease != nil {
					t.Fatal("failed reservation returned a lease")
				}
				return
			}
			if err != nil {
				t.Fatalf("acquire after mkdir race: %v", err)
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
	lease, err := acquireJobAdmissionInDir(dir, false, os.MkdirAll, func(path string, flags int, mode os.FileMode) (*os.File, error) {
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
