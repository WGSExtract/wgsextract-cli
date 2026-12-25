package server

import (
	"os"
	"path/filepath"
	"testing"
)

// A folder swapped in at an allowed path isn't the allowed folder, even if ReFS
// gave it the same 64-bit index (#2995).
func TestPinnedRootNeedsTheCompleteFolderID(t *testing.T) {
	root := realServerTempDir(t)
	file := filepath.Join(root, "kit.txt")
	if err := os.WriteFile(file, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	pins := pinAllowedRoots([]string{root})
	if _, _, _, err := statConfinedRegularFile(file, []string{root}, pins); err != nil {
		t.Fatalf("the pinned folder was refused: %v", err)
	}
	pins[0].id.Ino128 = "36893488147419103239"
	if _, _, _, err := statConfinedRegularFile(file, []string{root}, pins); err == nil {
		t.Error("a folder that only shares the 64-bit index was accepted")
	}
}
