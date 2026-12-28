package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestSnapshotReadDirFailureNotPublished(t *testing.T) {
	for _, workers := range []int{1, 2} {
		for _, fault := range []error{os.ErrNotExist, syscall.EIO, os.ErrPermission} {
			t.Run(fmt.Sprintf("workers%d/%v", workers, fault), func(t *testing.T) {
				ctx := context.Background()
				root := realTempDir(t)
				bad := filepath.Join(root, "Bob")
				writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
				writeFile(t, filepath.Join(bad, "b.vcf"), []byte("##fileformat=VCFv4.2\n"))
				writeFile(t, filepath.Join(bad, GenomeConfigFileName), []byte("[entry]\nname = \"Bob\"\nkind = \"genome\"\n\n[[files]]\npath = \"b.vcf\"\nrole = \"vcf\"\n"))
				svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, Workers: workers, CacheDir: realTempDir(t)})
				defer svc.Close()
				useSettledObservationClock(svc)
				if fault == os.ErrPermission {
					svc.openChildDir = func(dir *os.File, name string) (*os.File, error) {
						if filepath.Join(dir.Name(), name) == bad {
							return nil, &os.PathError{Op: "open", Path: bad, Err: fault}
						}
						return confined.OpenChildDirNoFollow(dir, name)
					}
				} else {
					svc.readDir = func(dir *os.File, size int) ([]os.DirEntry, error) {
						if dir.Name() == bad {
							return nil, fault
						}
						return dir.ReadDir(size)
					}
				}
				lib, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
				if err != nil || len(lib.People) != 1 || lib.People[0].Name != "Alice" {
					t.Fatalf("healthy folder lost after ReadDir failure: %+v, %v", lib, err)
				}
				if fault == os.ErrNotExist {
					if len(lib.RootDiagnostics) != 0 {
						t.Errorf("vanished folder generated a warning: %+v", lib.RootDiagnostics)
					}
				} else if len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != bad || lib.RootDiagnostics[0].Reason != "unreadable" {
					t.Errorf("missing unreadable folder warning: %+v", lib.RootDiagnostics)
				}
				if svc.cache.published != nil || svc.cache.lastSnapshot != nil || svc.cache.lastDesktopSnapshot != nil || svc.cache.dirs[bad] != nil {
					t.Fatal("published an incomplete scan")
				}
				remote, err := svc.Snapshot(ctx, SnapshotOptions{RedactRemote: true})
				if err != nil || len(remote.People) != 1 || len(remote.RootDiagnostics) != len(lib.RootDiagnostics) || (len(remote.RootDiagnostics) > 0 && remote.RootDiagnostics[0].Root != "") {
					t.Fatalf("remote diagnostic not redacted: %+v, %v", remote, err)
				}
				svc.readDir = (*os.File).ReadDir
				svc.openChildDir = confined.OpenChildDirNoFollow
				lib, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
				if err != nil || len(lib.People) != 2 || len(lib.RootDiagnostics) != 0 {
					t.Fatalf("recovered scan reused incomplete directory: %+v, err=%v", lib, err)
				}
			})
		}
	}
}

func TestEditPersonReadDirFailure(t *testing.T) {
	for _, when := range []string{"persistent", "afterCommit"} {
		t.Run(when, func(t *testing.T) {
			ctx := context.Background()
			svc, root, state, _ := newMutationTestFixture(t, false, false)
			defer svc.Close()
			folder := filepath.Join(root, "Alice")
			bad := filepath.Join(root, "Bob")
			writeFile(t, filepath.Join(folder, "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
			writeFile(t, filepath.Join(bad, "b.vcf"), []byte("##fileformat=VCFv4.2\n"))
			registry := filepath.Join(state, "library.json")
			var failedAfterCommit atomic.Bool
			svc.readDir = func(dir *os.File, size int) ([]os.DirEntry, error) {
				if dir.Name() == bad {
					if _, err := os.Stat(registry); err == nil {
						failedAfterCommit.Store(true)
						return nil, syscall.EIO
					}
					if when == "persistent" {
						return nil, syscall.EIO
					}
				}
				return dir.ReadDir(size)
			}
			lib, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			res, err := svc.EditPerson(ctx, PathID(folder), EditPersonRequest{Version: lib.Version, Name: "Alicia"})
			if err != nil || res == nil || !failedAfterCommit.Load() {
				t.Fatalf("edit with failing rescan: %+v, %v; fault after commit=%v", res, err, failedAfterCommit.Load())
			}
			fresh, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(fresh.People) != 1 || fresh.People[0].Name != "Alicia" || fresh.Version != res.Version || len(fresh.RootDiagnostics) != 1 || fresh.RootDiagnostics[0].Root != bad {
				t.Fatalf("saved edit or warning missing: %+v, %v", fresh, err)
			}
		})
	}
}

func TestSerialScanChildOpenExhaustion(t *testing.T) {
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	for _, fault := range []error{syscall.EMFILE, syscall.ENOMEM} {
		svc := NewService(Options{AllowedRoots: []string{root}, Workers: 1})
		svc.openChildDir = func(*os.File, string) (*os.File, error) { return nil, fault }
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); !errors.Is(err, fault) {
			t.Errorf("serial child open: got %v, want %v", err, fault)
		}
	}
}

func TestSnapshotScopeFailure(t *testing.T) {
	ctx := context.Background()
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
	warm := NewService(Options{AllowedRoots: []string{root}})
	useSettledObservationClock(warm)
	if _, err := warm.Snapshot(ctx, SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	fault := errors.New("scope setup failed")
	restore := dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return fault })
	defer restore()
	if err := runScanWorkers(2, func() error { return nil }); !errors.Is(err, fault) {
		t.Errorf("parallel worker: got %v, want setup failure", err)
	}
	if warm.validateCachedTree(ctx, warm.cache.published, []string{root}, 1, false, dataless.IsOnlineOnlyPath) {
		t.Error("scope setup failure accepted a cache hit")
	}
	cold := NewService(Options{AllowedRoots: []string{root}})
	if _, err := cold.Snapshot(ctx, SnapshotOptions{}); !errors.Is(err, fault) {
		t.Errorf("cold walk: got %v, want setup failure", err)
	}
	if _, _, _, err := cold.walkAllowedRoots(ctx, cold.opts, 0, []string{root}, nil, "", dataless.IsOnlineOnlyPath); !errors.Is(err, fault) {
		t.Errorf("mutation walk: got %v, want setup failure", err)
	}
}

func TestParallelScanNestedOpenFailure(t *testing.T) {
	for _, fail := range []string{"reopen", "grandchild"} {
		t.Run(fail, func(t *testing.T) {
			root := realTempDir(t)
			folder := filepath.Join(root, "Bob")
			nested := filepath.Join(folder, "results")
			writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
			writeFile(t, filepath.Join(nested, "b.vcf"), []byte("##fileformat=VCFv4.2\n"))
			svc := NewService(Options{AllowedRoots: []string{root}, Workers: 2})
			defer svc.Close()
			var opens atomic.Int32
			bad := nested
			if fail == "reopen" {
				bad = folder
			}
			svc.openChildDir = func(dir *os.File, name string) (*os.File, error) {
				if filepath.Join(dir.Name(), name) == bad && (fail == "grandchild" || opens.Add(1) == 2) {
					return nil, syscall.EIO
				}
				return confined.OpenChildDirNoFollow(dir, name)
			}
			lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			if len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != bad || svc.cache.published != nil {
				t.Fatalf("failed open of %s: diagnostics=%v, published=%v", bad, lib.RootDiagnostics, svc.cache.published != nil)
			}
		})
	}
}

func TestLostFoundAtDriveRoot(t *testing.T) {
	root := filepath.VolumeName(realTempDir(t)) + string(filepath.Separator)
	if !unreadableLostFound(t.Context(), filepath.Join(root, "lost+found"), os.ErrPermission) {
		t.Error("permission-denied lost+found at the drive root should be skipped")
	}
	if unreadableLostFound(t.Context(), filepath.Join(root, "Lost+Found"), os.ErrPermission) ||
		unreadableLostFound(t.Context(), filepath.Join(root, "lost+found"), syscall.EIO) {
		t.Error("exemption requires the literal name and a permission error")
	}
}

func TestSkippedChildOpenDoesNotWarn(t *testing.T) {
	for _, fault := range []error{os.ErrNotExist, confined.ErrSymlink} {
		root := realTempDir(t)
		writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
		svc := NewService(Options{AllowedRoots: []string{root}})
		defer svc.Close()
		svc.openChildDir = func(*os.File, string) (*os.File, error) { return nil, fault }
		lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
		if err != nil || len(lib.RootDiagnostics) != 0 {
			t.Fatalf("unexpected warning for %v: %+v, %v", fault, lib, err)
		}
	}
}
