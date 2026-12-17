//go:build !windows

package library

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestSymlinkEscapeRefused(t *testing.T) {
	allowed := realTempDir(t)
	outside := realTempDir(t)

	// Create sensitive BAM outside allowed root.
	outsideBAM := filepath.Join(outside, "secret.bam")
	writeFile(t, outsideBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	outsideDir := filepath.Join(outside, "outside_person")
	writeFile(t, filepath.Join(outsideDir, "escaped.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	// Create valid local person + file symlink escape + dir symlink escape inside allowed root.
	personDir := filepath.Join(allowed, "jane")
	writeFile(t, filepath.Join(personDir, "legit.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	if err := os.Symlink(outsideBAM, filepath.Join(personDir, "escape_file.bam")); err != nil {
		t.Fatalf("symlink file: %v", err)
	}
	if err := os.Symlink(outsideDir, filepath.Join(allowed, "escape_dir")); err != nil {
		t.Fatalf("symlink dir: %v", err)
	}

	svc := NewService(Options{AllowedRoots: []string{allowed}})
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(lib.People) != 1 || lib.People[0].Name != "Jane" {
		t.Fatalf("expected only Jane (escaped dir symlink refused), got %+v", lib.People)
	}
	if len(lib.People[0].Files) != 1 || lib.People[0].Files[0].Name != "legit.bam" {
		t.Fatalf("expected only legit.bam (escaped file symlink refused), got %+v", lib.People[0].Files)
	}
	if len(lib.Unassigned) != 0 || len(lib.Unlisted) != 0 {
		t.Fatalf("expected zero unassigned/unlisted escaped files, got unassigned=%+v unlisted=%+v", lib.Unassigned, lib.Unlisted)
	}
}

func TestOnlineOnlyUnreadableFileNeverOpened(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root bypasses chmod 0000")
	}
	root := realTempDir(t)
	pdir := filepath.Join(root, "dana")
	placeholder := filepath.Join(pdir, "evicted.cram")
	writeFile(t, placeholder, []byte("placeholder-bytes"))
	if err := os.Chmod(placeholder, 0o000); err != nil {
		t.Fatalf("chmod 0000: %v", err)
	}
	defer os.Chmod(placeholder, 0o644)

	svc := NewService(Options{
		AllowedRoots: []string{root},
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Base(p) == "evicted.cram", nil
		},
	})
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	dana := findPersonByName(t, lib, "Dana")
	f := findFileByName(t, dana.Files, "evicted.cram")
	if f.Kind != KindCRAM || f.Status != StatusOnlineOnly || !f.OnlineOnly {
		t.Fatalf("expected evicted.cram indexed from stat alone without opening, got %+v", f)
	}
}
