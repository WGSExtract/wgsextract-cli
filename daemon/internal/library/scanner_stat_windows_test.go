package library

import (
	"context"
	"os"
	"slices"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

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
