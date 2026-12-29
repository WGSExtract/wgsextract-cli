//go:build !windows

package library

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"os"
	"path/filepath"
	"testing"
)

func TestSavedSecondParentOpenFailureRetries(t *testing.T) {
	root := realTempDir(t)
	dir := filepath.Join(root, ".hidden")
	path := filepath.Join(dir, "sample.vcf")
	writeFile(t, path, []byte(retryVCFHeader))
	registry := filepath.Join(realTempDir(t), "library.json")
	raw, _ := json.Marshal(RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(path): {Location: path}}})
	writeFile(t, registry, raw)
	denied := false
	svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry, IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
		if p == path && !denied {
			denied = true
			if err := os.Chmod(dir, 0); err != nil {
				t.Fatal(err)
			}
		}
		return false, nil
	}})
	defer svc.Close()
	defer os.Chmod(dir, 0700)
	useSettledObservationClock(svc)
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	if !denied {
		t.Fatal("dependency probe not reached")
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	second, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_ = retryFile(t, second, path)
}

func TestBrowseLinkPreservesTargetIOErrors(t *testing.T) {
	root := realTempDir(t)
	folder := filepath.Join(root, "data")
	writeFile(t, filepath.Join(folder, "sample.vcf"), []byte(retryVCFHeader))
	if err := os.Symlink("data/sample.vcf", filepath.Join(root, "alias.vcf")); err != nil {
		t.Fatal(err)
	}
	rootFD, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer rootFD.Close()
	folderFD, err := confined.OpenDirNoFollow(folder)
	if err != nil {
		t.Fatal(err)
	}
	defer folderFD.Close()
	if err := os.Chmod(folder, 0); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(folder, 0700)
	_, fds, _, _, _, err := resolveBrowseChild(root, rootFD, rootFD, nil, "alias.vcf", nil)
	for _, f := range fds {
		_ = f.Close()
	}
	if !errors.Is(err, os.ErrPermission) {
		t.Fatalf("file link hid target open failure: %v", err)
	}
	fds, _, _, err = walkHopsInRootFD(folder, folderFD, []string{"sample.vcf"}, true)
	for _, f := range fds {
		_ = f.Close()
	}
	if !errors.Is(err, os.ErrPermission) {
		t.Fatalf("link walk hid target stat failure: %v", err)
	}
}
