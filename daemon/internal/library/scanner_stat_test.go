package library

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestSnapshotChildStatPermissionPublished(t *testing.T) {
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
				if svc.cache.published == nil {
					t.Error("permission denial prevented publication")
				}
			}
			before := svc.Stats()
			if got, err := svc.ResolveFileLocation(t.Context(), PathID(filepath.Join(root, "Alice", "a.vcf")), SnapshotOptions{IncludeUnlisted: true}); err != nil || got == nil {
				t.Fatalf("healthy lookup: %v %v", got, err)
			}
			if svc.Stats().FileResolveHits != before.FileResolveHits+1 || svc.Stats().SnapshotMisses != before.SnapshotMisses {
				t.Error("healthy lookup rescanned permission-denied sibling")
			}
			if svc.Stats().SnapshotHits == 0 {
				t.Error("stable permission denial prevented snapshot reuse")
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
	if runtime.GOOS != "windows" && os.Geteuid() == 0 {
		t.Skip("root bypasses directory permissions")
	}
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
	if runtime.GOOS != "windows" && os.Geteuid() == 0 {
		t.Skip("root bypasses directory permissions")
	}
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

func TestSnapshotStatFailuresWarnOncePerFolder(t *testing.T) {
	for _, workers := range []int{1, 2} {
		t.Run(fmt.Sprint(workers), func(t *testing.T) {
			root := realTempDir(t)
			folder := filepath.Join(root, "Bob")
			paths := []string{filepath.Join(folder, "a.vcf"), filepath.Join(folder, "b.vcf")}
			for _, path := range paths {
				writeFile(t, path, []byte(retryVCFHeader))
			}
			registry := filepath.Join(realTempDir(t), "library.json")
			data, err := json.Marshal(RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(paths[0]): {Location: paths[0]}}})
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, registry, data)
			for _, path := range paths {
				denyChildStat(t, folder, path)
			}
			svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry, Workers: workers})
			defer svc.Close()
			lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			if len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != folder {
				t.Fatalf("want one folder warning: %v", lib.RootDiagnostics)
			}
		})
	}
}

func TestSnapshotRefusedChildNameSilent(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("backslash is a Windows path separator")
	}
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, `D:\genomes\sample.vcf`), []byte(retryVCFHeader))
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil || len(lib.RootDiagnostics) != 0 || svc.cache.published == nil {
		t.Fatalf("refused name warned: %v %v", lib, err)
	}
}

func TestSnapshotBudgetExhaustedReopenFailure(t *testing.T) {
	if runtime.GOOS != "windows" && os.Geteuid() == 0 {
		t.Skip("root bypasses directory permissions")
	}
	root := realTempDir(t)
	for _, folder := range []string{"Alice", "Bob", "Carol"} {
		for i := range 300 {
			writeFile(t, filepath.Join(root, folder, fmt.Sprintf("%03d.dat", i)), nil)
		}
	}
	svc := NewService(Options{AllowedRoots: []string{root}, Workers: 2, MaxEntries: 300})
	defer svc.Close()
	var alice, bob atomic.Int32
	var captured sync.WaitGroup
	captured.Add(2)
	svc.readDir = func(dir *os.File, size int) ([]os.DirEntry, error) {
		entries, err := dir.ReadDir(size)
		name := filepath.Base(dir.Name())
		first := name == "Alice" && alice.Load() == 1 || name == "Bob" && bob.Load() == 1
		if first && size != readDirBatchSize {
			// Both workers consume the initial allowance before Carol is dequeued.
			// Removing their files makes room during the ordered rescans, forcing
			// Carol through the budgetExhausted reopen rather than the worker open.
			captured.Done()
			captured.Wait()
			for i := range 300 {
				if err := os.Remove(filepath.Join(dir.Name(), fmt.Sprintf("%03d.dat", i))); err != nil {
					t.Error(err)
				}
			}
		}
		return entries, err
	}
	var fallback bool
	svc.openChildDir = func(parent *os.File, name string) (*os.File, error) {
		switch name {
		case "Alice":
			alice.Add(1)
		case "Bob":
			bob.Add(1)
		case "Carol":
			fallback = alice.Load() == 2 && bob.Load() == 2
			denySavedFolderRead(t, filepath.Join(root, name))
		}
		return confined.OpenChildDirNoFollow(parent, name)
	}
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if !fallback || len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != filepath.Join(root, "Carol") || svc.cache.published != nil {
		t.Fatalf("budget-exhausted reopen: fallback=%v warnings=%v", fallback, lib.RootDiagnostics)
	}
}

func TestScanSingleDirSkipsDriveSystemEntries(t *testing.T) {
	root := realTempDir(t)
	for _, name := range []string{"System Volume Information", "$RECYCLE.BIN"} {
		if err := os.Mkdir(filepath.Join(root, name), 0700); err != nil {
			t.Fatal(err)
		}
	}
	fd, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer fd.Close()
	meta, err := confined.FileHandleMeta(fd)
	if err != nil {
		t.Fatal(err)
	}
	svc := NewService(Options{})
	defer svc.Close()
	entries, files := 0, 0
	// The scan's display path is a drive root; all I/O remains on our temp handle.
	drive := filepath.VolumeName(root) + string(filepath.Separator)
	result, _, _, err := svc.scanSingleDir(t.Context(), fd, drive, drive, stampFromMeta(meta), "", svc.opts, &entries, &files, func(context.Context, string) (bool, error) { return false, nil })
	if err != nil || len(result.Subdirs) != 0 || len(result.childStatFailures) != 0 {
		t.Fatalf("system entries reached scan: %+v %v", result, err)
	}
}

func TestSnapshotIrrelevantFileStatFailureSilent(t *testing.T) {
	root := realTempDir(t)
	folder := filepath.Join(root, "Bob")
	for _, name := range []string{"pagefile.sys", "swapfile.sys", "hiberfil.sys", "notes.pdf"} {
		path := filepath.Join(folder, name)
		writeFile(t, path, nil)
	}
	for _, name := range []string{"pagefile.sys", "swapfile.sys", "hiberfil.sys", "notes.pdf"} {
		denyChildStat(t, folder, filepath.Join(folder, name))
	}
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil || len(lib.RootDiagnostics) != 0 || svc.cache.published == nil {
		t.Fatalf("irrelevant files warned: %+v %v", lib, err)
	}
}

func TestStatResourceExhaustionClassification(t *testing.T) {
	for _, err := range []error{syscall.EMFILE, syscall.ENFILE, syscall.ENOMEM} {
		if !isResourceExhaustionErr(&os.PathError{Op: "stat", Err: err}) {
			t.Errorf("resource error not fatal: %v", err)
		}
	}
}
