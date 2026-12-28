package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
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
