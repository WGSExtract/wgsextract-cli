package library

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestPermissionHelpersRestorePythonMkdtempACL(t *testing.T) {
	output, err := exec.Command("python", "-c", "import sys,tempfile; assert sys.version_info >= (3,13); print(tempfile.mkdtemp(dir=sys.argv[1]))", t.TempDir()).CombinedOutput()
	if err != nil {
		t.Fatalf("Python private directory: %s %v", output, err)
	}
	root := strings.TrimSpace(string(output))
	for _, mode := range []string{"directory", "child-stat"} {
		t.Run(mode, func(t *testing.T) {
			folder := filepath.Join(root, mode)
			file := filepath.Join(folder, "sample.vcf")
			writeFile(t, file, []byte(retryVCFHeader))
			snapshot := func() []byte {
				t.Helper()
				path := filepath.Join(t.TempDir(), "saved.acl")
				if out, err := exec.Command("icacls", folder, "/save", path, "/T", "/Q").CombinedOutput(); err != nil {
					t.Fatalf("save exact test ACL: %s %v", out, err)
				}
				data, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				return data
			}
			before := snapshot()
			t.Run("deny-and-restore", func(t *testing.T) {
				if mode == "directory" {
					denySavedFolderRead(t, folder)
				} else {
					denyChildStat(t, folder, file)
				}
				probe := folder
				if mode == "child-stat" {
					probe = file
				}
				parent, err := confined.OpenDirNoFollow(filepath.Dir(probe))
				if err != nil {
					t.Fatal(err)
				}
				_, err = confined.StatChildNoFollow(parent, filepath.Base(probe))
				_ = parent.Close()
				if !errors.Is(err, os.ErrPermission) {
					t.Fatalf("fixture must deny metadata read: %v", err)
				}
			})
			if got := snapshot(); !bytes.Equal(got, before) {
				t.Fatalf("restored ACL differs from original: before=%q after=%q", before, got)
			}
			if _, err := os.ReadFile(file); err != nil {
				t.Fatalf("restored file is unreadable: %v", err)
			}
		})
	}
}

func TestWindowsPagefileMetadataProbe(t *testing.T) {
	root := os.Getenv("SystemDrive") + `\`
	fd, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer fd.Close()
	names := []string{"pagefile.sys", "swapfile.sys", "hiberfil.sys"}
	for _, name := range names {
		meta, err := confined.StatChildNoFollow(fd, name)
		t.Logf("%s: metadata=%+v error=%v", name, meta, err)
	}
	meta, err := confined.FileHandleMeta(fd)
	if err != nil {
		t.Fatal(err)
	}
	svc := NewService(Options{})
	defer svc.Close()
	svc.readDir = func(dir *os.File, size int) ([]os.DirEntry, error) {
		entries, err := dir.ReadDir(size)
		filtered := entries[:0]
		for _, entry := range entries {
			if slices.Contains(names, entry.Name()) {
				filtered = append(filtered, entry)
			}
		}
		return filtered, err
	}
	entries, files := 0, 0
	result, _, _, err := svc.scanSingleDir(t.Context(), fd, root, root, stampFromMeta(meta), "", svc.opts, &entries, &files, func(context.Context, string) (bool, error) { return false, nil })
	if err != nil || len(result.childStatFailures) != 0 {
		t.Fatalf("page files produced scan errors: %+v %v", result, err)
	}
}
