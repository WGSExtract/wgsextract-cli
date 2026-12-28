package library

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestVerifyRegularFileTwoDotOutsideJunction(t *testing.T) {
	allowed, outside := realTempDir(t), realTempDir(t)
	writeFile(t, filepath.Join(outside, "..foo"), []byte("outside"))
	junction := filepath.Join(allowed, "junction")
	if output, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", junction, outside).CombinedOutput(); err != nil {
		t.Fatalf("junction: %v %s", err, output)
	}
	path := filepath.Join(junction, "..foo")
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
	if _, err := VerifyRegularFileInRoots(path, []string{allowed}); err == nil {
		t.Fatal("accepted an outside file through a junction")
	}
}
