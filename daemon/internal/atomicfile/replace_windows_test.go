package atomicfile

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestReplaceWithFallback(t *testing.T) {
	for _, tc := range []struct {
		name       string
		posixErr   error
		legacyErrs []error
		wantErr    error
		wantCalls  int
		wantPauses int
	}{
		{name: "posix success"},
		{name: "posix access denied", posixErr: syscall.ERROR_ACCESS_DENIED, wantErr: syscall.ERROR_ACCESS_DENIED},
		{name: "posix sharing violation", posixErr: errorSharingViolation, wantErr: errorSharingViolation},
		{name: "unsupported", posixErr: errorNotSupported, legacyErrs: []error{nil}, wantCalls: 1},
		{name: "invalid function", posixErr: syscall.Errno(1), legacyErrs: []error{nil}, wantCalls: 1},
		{name: "invalid parameter retries", posixErr: errorInvalidParameter,
			legacyErrs: []error{&os.LinkError{Err: errorSharingViolation}, syscall.ERROR_ACCESS_DENIED, nil}, wantCalls: 3, wantPauses: 2},
		{name: "other fallback error", posixErr: errorNotSupported,
			legacyErrs: []error{syscall.ERROR_FILE_NOT_FOUND}, wantErr: syscall.ERROR_FILE_NOT_FOUND, wantCalls: 1},
		{name: "bounded retries", posixErr: errorNotSupported,
			legacyErrs: []error{errorSharingViolation}, wantErr: errorSharingViolation, wantCalls: renameAttempts, wantPauses: renameAttempts - 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls, pauses int
			err := replaceWithFallback("source", "target", func(source, target string) error {
				if source != "source" || target != "target" {
					t.Fatal("rename paths changed")
				}
				return tc.posixErr
			}, func(_, _ string) error {
				index := min(calls, len(tc.legacyErrs)-1)
				calls++
				if index < 0 {
					t.Fatal("unexpected fallback")
				}
				return tc.legacyErrs[index]
			}, func(delay time.Duration) {
				pauses++
				if delay != renameRetryDelay {
					t.Fatalf("retry delay = %v, want %v", delay, renameRetryDelay)
				}
			})
			if !errors.Is(err, tc.wantErr) || calls != tc.wantCalls || pauses != tc.wantPauses {
				t.Fatalf("err=%v calls=%d pauses=%d; want %v %d %d", err, calls, pauses, tc.wantErr, tc.wantCalls, tc.wantPauses)
			}
		})
	}
}

func TestReplaceFallbackWritesCompleteContent(t *testing.T) {
	dir := t.TempDir()
	target, source := filepath.Join(dir, "config.toml"), filepath.Join(dir, "config.tmp")
	if err := os.WriteFile(target, []byte("old complete content"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(source, []byte("new complete content"), 0o600); err != nil {
		t.Fatal(err)
	}
	err := replaceWithFallback(source, target, func(_, _ string) error {
		return errorNotSupported
	}, os.Rename, func(time.Duration) { t.Fatal("unexpected retry") })
	if err != nil {
		t.Fatal(err)
	}
	current, err := os.ReadFile(target)
	if err != nil || string(current) != "new complete content" {
		t.Fatalf("fallback replacement: %q, %v", current, err)
	}
	if _, err := os.Stat(source); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("rename source remains: %v", err)
	}
}

func TestReplaceKeepsOpenReadersOnOldContent(t *testing.T) {
	dir := t.TempDir()
	target, source := filepath.Join(dir, "config.toml"), filepath.Join(dir, "config.tmp")
	if err := os.WriteFile(target, []byte("old complete content"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(source, []byte("new complete content"), 0o600); err != nil {
		t.Fatal(err)
	}
	f, _, err := confined.OpenRegularInDirNoFollow(dir, "config.toml", false)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := Replace(source, target); err != nil {
		t.Fatal(err)
	}
	old, err := io.ReadAll(f)
	if err != nil || string(old) != "old complete content" {
		t.Fatalf("open reader: %q, %v", old, err)
	}
	current, err := os.ReadFile(target)
	if err != nil || string(current) != "new complete content" {
		t.Fatalf("new reader: %q, %v", current, err)
	}
	if _, err := os.Stat(source); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("rename source remains: %v", err)
	}
}
