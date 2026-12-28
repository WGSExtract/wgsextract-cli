package library

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync/atomic"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestSnapshotChildStatFailureNotPublished(t *testing.T) {
	for _, workers := range []int{1, 2} {
		t.Run(fmt.Sprintf("workers%d", workers), func(t *testing.T) {
			root := realTempDir(t)
			parent := filepath.Join(root, "Bob")
			bad := filepath.Join(parent, "results")
			writeFile(t, filepath.Join(bad, "b.vcf"), []byte(retryVCFHeader))
			writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte(retryVCFHeader))
			restore := denyChildStat(t, parent, bad)
			fd, err := confined.OpenDirNoFollow(parent)
			if err != nil {
				t.Fatal(err)
			}
			_, err = confined.StatChildNoFollow(fd, "results")
			_ = fd.Close()
			if !errors.Is(err, os.ErrPermission) {
				t.Fatalf("fixture must deny child stat, got %v", err)
			}
			svc := NewService(Options{AllowedRoots: []string{root}, Workers: workers, CacheDir: realTempDir(t)})
			defer svc.Close()
			useSettledObservationClock(svc)
			for _, remote := range []bool{false, true} {
				lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true, RedactRemote: remote})
				if err != nil {
					t.Fatal(err)
				}
				wantPath := bad
				if remote {
					wantPath = ""
				}
				if len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != wantPath || lib.RootDiagnostics[0].Reason != "unreadable" {
					t.Errorf("missing child stat warning: %+v", lib.RootDiagnostics)
				}
				if len(lib.People) == 0 || lib.People[0].Name != "Alice" || len(lib.People[0].Files) != 1 {
					t.Errorf("healthy folder lost: %+v", lib.People)
				}
				if svc.cache.published != nil || svc.cache.lastSnapshot != nil || svc.cache.lastDesktopSnapshot != nil || svc.cache.dirs[parent] != nil {
					t.Error("cached an incomplete stat scan")
				}
			}
			restore()
			lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(lib.People) != 2 || len(lib.RootDiagnostics) != 0 {
				t.Fatalf("recovered scan reused incomplete directory: %+v, %v", lib, err)
			}
		})
	}
}

// Unix can list a directory without search permission; Windows denies the
// metadata-only child handle with an ACL while leaving the parent readable.
func denyChildStat(t *testing.T, parent, child string) func() {
	t.Helper()
	var restore func()
	if runtime.GOOS == "windows" {
		account := os.Getenv("USERNAME")
		if out, err := exec.Command("icacls", child, "/deny", account+":(RX)").CombinedOutput(); err != nil {
			t.Fatalf("deny child metadata: %s %v", out, err)
		}
		restore = func() {
			if out, err := exec.Command("icacls", child, "/remove:d", account, "/Q").CombinedOutput(); err != nil {
				t.Errorf("restore child metadata: %s %v", out, err)
			}
		}
	} else {
		if err := os.Chmod(parent, 0o644); err != nil {
			t.Fatal(err)
		}
		restore = func() {
			if err := os.Chmod(parent, 0o700); err != nil {
				t.Error(err)
			}
		}
	}
	t.Cleanup(restore)
	return restore
}

func TestSnapshotLowBudgetChildOpenFailure(t *testing.T) {
	for _, workers := range []int{1, 2} {
		for _, budget := range []int{128, 300} {
			t.Run(fmt.Sprintf("workers%d/entries%d", workers, budget), func(t *testing.T) {
				root := realTempDir(t)
				bad := filepath.Join(root, "Bob")
				writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte(retryVCFHeader))
				writeFile(t, filepath.Join(bad, "b.vcf"), []byte(retryVCFHeader))
				failOnOpen := int32(1)
				if budget == 300 && workers == 2 {
					// Both siblings fit in the initial allowance, but Bob cannot fit
					// after Alice's ordered result. Its exact-budget rescan reopens it.
					for i := range 200 {
						writeFile(t, filepath.Join(root, "Alice", fmt.Sprintf("%03d.dat", i)), nil)
					}
					for i := range 100 {
						writeFile(t, filepath.Join(bad, fmt.Sprintf("%03d.dat", i)), nil)
					}
					failOnOpen = 2
				}
				svc := NewService(Options{AllowedRoots: []string{root}, Workers: workers, MaxEntries: budget})
				defer svc.Close()
				var opens atomic.Int32
				svc.openChildDir = func(parent *os.File, name string) (*os.File, error) {
					if filepath.Join(parent.Name(), name) == bad && opens.Add(1) == failOnOpen {
						denySavedFolderRead(t, bad)
					}
					return confined.OpenChildDirNoFollow(parent, name)
				}
				lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
				if err != nil {
					t.Fatal(err)
				}
				if opens.Load() != failOnOpen || len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != bad || lib.RootDiagnostics[0].Reason != "unreadable" || svc.cache.published != nil {
					t.Fatalf("low-budget open failure lost: opens=%d diagnostics=%v published=%v", opens.Load(), lib.RootDiagnostics, svc.cache.published != nil)
				}
			})
		}
	}
}

func TestDriveSystemEntry(t *testing.T) {
	root := filepath.VolumeName(realTempDir(t)) + string(filepath.Separator)
	for _, name := range []string{"System Volume Information", "$RECYCLE.BIN", "system volume information", "$recycle.bin"} {
		if !driveSystemEntry(root, name) {
			t.Errorf("drive-owned entry not skipped: %s", name)
		}
		if driveSystemEntry(filepath.Join(root, "people"), name) || driveSystemEntry(".", name) {
			t.Errorf("user folder skipped: %s", name)
		}
	}
	if driveSystemEntry(root, "Alice") || driveSystemEntry(root, "lost+found") {
		t.Error("ordinary folder skipped before metadata inspection")
	}
}
