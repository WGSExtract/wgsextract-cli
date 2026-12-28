package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestSnapshotReadDirFailureNotPublished(t *testing.T) {
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	svc := NewService(Options{AllowedRoots: []string{root}})
	useSettledObservationClock(svc)
	svc.readDir = func(*os.File, int) ([]os.DirEntry, error) { return nil, syscall.EIO }
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); !errors.Is(err, syscall.EIO) {
		t.Errorf("ReadDir fault: got %v, want EIO", err)
	}
	svc.readDir = (*os.File).ReadDir
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil || len(lib.People) != 1 || len(lib.People[0].Files) != 1 {
		t.Fatalf("recovered scan reused incomplete directory: %+v, err=%v", lib, err)
	}
}

func TestSerialScanChildOpenExhaustion(t *testing.T) {
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	for _, fault := range []error{syscall.EMFILE, syscall.ENOMEM} {
		svc := NewService(Options{AllowedRoots: []string{root}, Workers: 1})
		svc.openChildDir = func(*os.File, string) (*os.File, error) { return nil, fault }
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); !errors.Is(err, fault) {
			t.Errorf("serial child open: got %v, want %v", err, fault)
		}
	}
}

func TestSnapshotScopeFailure(t *testing.T) {
	ctx := context.Background()
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	warm := NewService(Options{AllowedRoots: []string{root}})
	useSettledObservationClock(warm)
	if _, err := warm.Snapshot(ctx, SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	fault := errors.New("scope setup failed")
	restore := dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return fault })
	defer restore()
	if err := runScanWorkers(2, func() error { return nil }); !errors.Is(err, fault) {
		t.Errorf("parallel worker: got %v, want setup failure", err)
	}
	if warm.validateCachedTree(ctx, warm.cache.published, []string{root}, 1, false, dataless.IsOnlineOnlyPath) {
		t.Error("scope setup failure accepted a cache hit")
	}
	cold := NewService(Options{AllowedRoots: []string{root}})
	if _, err := cold.Snapshot(ctx, SnapshotOptions{}); !errors.Is(err, fault) {
		t.Errorf("cold walk: got %v, want setup failure", err)
	}
	if _, _, _, err := cold.walkAllowedRoots(ctx, cold.opts, 0, []string{root}, nil, "", dataless.IsOnlineOnlyPath); !errors.Is(err, fault) {
		t.Errorf("mutation walk: got %v, want setup failure", err)
	}
}
