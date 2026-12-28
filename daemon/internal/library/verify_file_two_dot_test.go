package library

import (
	"os"
	"path/filepath"
	"testing"
)

func TestVerifyRegularFileTwoDotName(t *testing.T) {
	root := realTempDir(t)
	allowed := filepath.Join(root, "allowed")
	file := filepath.Join(allowed, "..foo")
	outside := filepath.Join(root, "outside.vcf")
	writeFile(t, file, []byte("data"))
	writeFile(t, outside, []byte("outside"))
	verified, err := VerifyRegularFileInRoots(file, []string{allowed})
	if err != nil {
		t.Fatalf("literal two-dot filename rejected: %v", err)
	}
	for _, path := range []string{"../outside.vcf", outside, allowed + string(filepath.Separator) + ".." + string(filepath.Separator) + "outside.vcf", allowed + string(filepath.Separator) + ".."} {
		if _, err := VerifyRegularFileInRoots(path, []string{allowed}); err == nil {
			t.Errorf("accepted outside path %q", path)
		}
	}
	link := filepath.Join(allowed, "link.vcf")
	if err := os.Symlink(outside, link); err == nil {
		if _, err := VerifyRegularFileInRoots(link, []string{allowed}); err == nil {
			t.Fatal("accepted outside symlink")
		}
	} else {
		t.Logf("symlink unavailable: %v", err)
	}
	if err := UnlinkVerifiedFile(verified, []string{allowed}, &verified.Stamp); err != nil {
		t.Fatalf("unlink literal two-dot filename: %v", err)
	}
	if _, err := os.Stat(file); !os.IsNotExist(err) {
		t.Fatalf("literal two-dot file still exists: %v", err)
	}
	if data, err := os.ReadFile(outside); err != nil || string(data) != "outside" {
		t.Fatalf("outside file changed: %q, %v", data, err)
	}
}
