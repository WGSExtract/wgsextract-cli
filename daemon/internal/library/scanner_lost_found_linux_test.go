package library

import (
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestSnapshotLostFoundAtFilesystemRoot(t *testing.T) {
	for _, tc := range []struct {
		name, folder, mountRoot string
		fault                   error
		exempt                  bool
	}{
		{"filesystemRoot", "lost+found", "/", os.ErrPermission, true},
		{"allowedRootOnly", "lost+found", "", os.ErrPermission, false},
		{"subfolderBindMount", "lost+found", "/subfolder", os.ErrPermission, false},
		{"caseSensitive", "Lost+Found", "/", os.ErrPermission, false},
		{"ioFailure", "lost+found", "/", syscall.EIO, false},
	} {
		for _, workers := range []int{1, 2} {
			t.Run(fmt.Sprintf("%s/workers%d", tc.name, workers), func(t *testing.T) {
				root := realTempDir(t)
				bad := filepath.Join(root, tc.folder)
				writeFile(t, filepath.Join(bad, "sample.vcf"), []byte("##fileformat=VCFv4.2\n"))
				writeFile(t, filepath.Join(root, "Alice", "a.vcf"), []byte("##fileformat=VCFv4.2\n"))
				orig := readLinuxMountinfo
				t.Cleanup(func() { readLinuxMountinfo = orig })
				readLinuxMountinfo = func() ([]byte, error) {
					mounts := "1 0 8:1 / / rw - ext4 /dev/a rw\n"
					if tc.mountRoot != "" {
						mounts += fmt.Sprintf("2 1 8:2 %s %s rw - ext4 /dev/b rw\n", tc.mountRoot, root)
					}
					return []byte(mounts), nil
				}
				svc := NewService(Options{AllowedRoots: []string{root}, Workers: workers})
				defer svc.Close()
				useSettledObservationClock(svc)
				svc.openChildDir = func(parent *os.File, name string) (*os.File, error) {
					if name == tc.folder {
						return nil, tc.fault
					}
					return confined.OpenChildDirNoFollow(parent, name)
				}
				snapshot := func() *Library {
					t.Helper()
					lib, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
					if err != nil {
						t.Fatal(err)
					}
					return lib
				}
				lib := snapshot()
				if !tc.exempt {
					if len(lib.RootDiagnostics) != 1 || lib.RootDiagnostics[0].Root != bad || svc.cache.published != nil {
						t.Errorf("expected warning and no publication: %v, published=%v", lib.RootDiagnostics, svc.cache.published != nil)
					}
					return
				}
				if len(lib.RootDiagnostics) != 0 || len(lib.People) != 1 || svc.cache.published == nil {
					t.Fatalf("unexpected warning or cache miss for inaccessible lost+found: %v", lib.RootDiagnostics)
				}
				snapshot()
				if svc.Stats().SnapshotHits != 1 {
					t.Error("inaccessible lost+found prevented a cache hit")
				}
				denyOpen := svc.openChildDir
				svc.openChildDir = confined.OpenChildDirNoFollow
				if len(snapshot().People) != 2 {
					t.Error("readable lost+found was ignored")
				}
				svc.openChildDir = denyOpen
				if len(snapshot().People) != 1 {
					t.Error("cached files remained visible after lost+found became inaccessible")
				}
			})
		}
	}
}
