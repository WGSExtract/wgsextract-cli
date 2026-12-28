package library

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
)

func TestScanChildStatFDExhaustion(t *testing.T) {
	if os.Args[len(os.Args)-1] != "stat-fd-child" {
		out, err := exec.Command(os.Args[0], "-test.run=^TestScanChildStatFDExhaustion$", "--", "stat-fd-child").CombinedOutput()
		if err != nil {
			t.Fatalf("fd exhaustion subprocess: %s %v", out, err)
		}
		return
	}
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "sample.vcf"), []byte(retryVCFHeader))
	svc := NewService(Options{AllowedRoots: []string{root}, Workers: 1})
	defer svc.Close()
	var original syscall.Rlimit
	if err := syscall.Getrlimit(syscall.RLIMIT_NOFILE, &original); err != nil {
		t.Fatal(err)
	}
	limited := original
	limited.Cur = 128
	if err := syscall.Setrlimit(syscall.RLIMIT_NOFILE, &limited); err != nil {
		t.Fatal(err)
	}
	var held []*os.File
	defer func() {
		for _, f := range held {
			_ = f.Close()
		}
		_ = syscall.Setrlimit(syscall.RLIMIT_NOFILE, &original)
	}()
	svc.readDir = func(dir *os.File, size int) ([]os.DirEntry, error) {
		entries, err := dir.ReadDir(size)
		for {
			f, openErr := os.Open("/dev/null")
			if openErr != nil {
				if !errors.Is(openErr, syscall.EMFILE) {
					t.Errorf("fill descriptor table: %v", openErr)
				}
				break
			}
			held = append(held, f)
		}
		return entries, err
	}
	if _, err := svc.Snapshot(t.Context(), SnapshotOptions{}); !errors.Is(err, syscall.EMFILE) {
		t.Fatalf("stat exhaustion must abort scan, got %v", err)
	}
}
