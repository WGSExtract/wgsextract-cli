package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestBrowseReadErrorAfterFirstBatch(t *testing.T) {
	root := realTempDir(t)
	if err := os.Mkdir(filepath.Join(root, "Alice"), 0o755); err != nil {
		t.Fatal(err)
	}
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	failure := errors.New("directory read failed after first batch")
	first := true
	svc.readDirNames = func(dir *os.File, size int) ([]string, error) {
		if first {
			first = false
			names, err := dir.Readdirnames(size)
			if err != nil || len(names) == 0 {
				t.Fatalf("first batch: %v, %v", names, err)
			}
			return names, nil
		}
		return nil, failure
	}
	if got, err := svc.Browse(context.Background(), PathID(root), "", false); got != nil || !errors.Is(err, failure) {
		t.Fatalf("Browse after partial read = %+v, %v; want no listing and the read error", got, err)
	}
}

func TestBrowseThreadPolicyFailure(t *testing.T) {
	root := realTempDir(t)
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	failure := errors.New("injected thread policy setup failure")
	defer dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return failure })()
	if got, err := svc.Browse(context.Background(), PathID(root), "", false); !errors.Is(err, failure) {
		t.Fatalf("Browse = %+v, %v; want setup error", got, err)
	}
}
