package library

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestDeletePersonPhotoPartialFailureInvalidatesCaches(t *testing.T) {
	root, state := realTempDir(t), realTempDir(t)
	folder := filepath.Join(root, "Alice")
	pid := PathID(folder)
	writeFile(t, filepath.Join(folder, "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	jpeg := makeTestJPEG(t, 96, 64, 1)
	writeFile(t, filepath.Join(folder, "person_photo.jpg"), jpeg)
	writeFile(t, filepath.Join(folder, "person_photo.png"), testPNGBytes)
	opts := Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(state, "library.json"), CacheDir: realTempDir(t)}
	svc := NewService(opts)
	defer svc.Close()
	ctx := context.Background()
	if _, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatal(err)
	}
	if err := svc.flushDiskCacheSync(); err != nil {
		t.Fatal(err)
	}
	hasWarm := func() bool {
		restart := NewService(opts)
		defer restart.Close()
		return restart.cache.warmSnapshot != nil
	}
	etag := strings.Repeat("a", 32)
	WriteCachedPhotoThumbnail(state, pid, etag, 64, GeneratePhotoThumbnail(jpeg, 64))
	if !hasWarm() || ReadCachedPhotoThumbnail(state, pid, etag, 64) == nil {
		t.Fatal("missing initial cache entries")
	}
	var first string
	svc.unlinkPhoto = func(dir *os.File, name string) error {
		if first != "" {
			return os.ErrPermission
		}
		first = name
		return confined.UnlinkChildNoFollow(dir, name)
	}
	removed, _, err := svc.DeletePersonPhoto(ctx, pid)
	if !removed || err == nil {
		t.Fatalf("partial delete: removed=%v, err=%v", removed, err)
	}
	if _, err := os.Stat(filepath.Join(folder, first)); !os.IsNotExist(err) {
		t.Fatalf("first photo not removed: %v", err)
	}
	if ReadCachedPhotoThumbnail(state, pid, etag, 64) != nil {
		t.Error("partial deletion retained cached thumbnail")
	}
	if hasWarm() {
		t.Error("partial deletion retained durable warm snapshot")
	}
}
