package library

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"testing"
)

func denySavedFolderRead(t *testing.T, folder string) {
	t.Helper()
	if runtime.GOOS == "windows" {
		account := os.Getenv("USERNAME")
		if out, err := exec.Command("icacls", folder, "/deny", account+":(OI)(CI)(RX)").CombinedOutput(); err != nil {
			t.Fatalf("deny test directory read: %s %v", out, err)
		}
		t.Cleanup(func() {
			if out, err := exec.Command("icacls", folder, "/remove:d", account, "/T", "/Q").CombinedOutput(); err != nil {
				t.Errorf("restore test ACL: %s %v", out, err)
			}
		})
	} else {
		if err := os.Chmod(folder, 0); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(folder, 0700) })
	}
}

func TestRegistryDependencyUnreadableIsDiagnosticNotMissing(t *testing.T) {
	for _, mode := range []string{"location", "browse", "catalog", "visible-duplicates", "root-spelling"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			folder := filepath.Join(root, ".hidden")
			if mode == "root-spelling" {
				folder = root
			}
			if mode == "browse" {
				folder = realTempDir(t)
			}
			if mode == "visible-duplicates" {
				folder = filepath.Join(root, "unreadable")
			}
			paths := []string{filepath.Join(folder, "sample.vcf")}
			if mode == "visible-duplicates" {
				paths = append(paths, filepath.Join(folder, "second.vcf"))
			}
			reg := RegistryFile{Visibility: map[string]RegistryVisEntry{}, Assignments: map[string]RegistryAssignment{}}
			opts := Options{AllowedRoots: []string{root}, BrowseRoots: []string{root, folder}, RegistryPath: filepath.Join(realTempDir(t), "library.json")}
			if mode == "root-spelling" {
				opts.AllowedRoots = []string{root + string(os.PathSeparator)}
			}
			for _, path := range paths {
				writeFile(t, path, []byte(retryVCFHeader))
				if mode == "browse" {
					reg.Assignments[PathID(path)] = RegistryAssignment{Root: PathID(folder), Path: filepath.Base(path), Location: path, Person: "person", Name: "Alice", Fingerprint: "not-read"}
				} else {
					reg.Visibility[PathID(path)] = RegistryVisEntry{Location: path}
				}
			}
			if mode == "catalog" {
				reg.Visibility = nil
				opts.MyGenomesRoot = root
				writeFile(t, filepath.Join(root, "Alice", GenomeConfigFileName), []byte("[entry]\nname='Alice'\nkind='genome'\n[[files]]\nrole='vcf'\npath='"+filepath.ToSlash(paths[0])+"'\n"))
			}
			raw, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			writeFile(t, opts.RegistryPath, raw)
			denySavedFolderRead(t, folder)
			svc := NewService(opts)
			defer svc.Close()
			useSettledObservationClock(svc)
			lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			if len(lib.RootDiagnostics) != 1 || normalizeConfiguredPath(lib.RootDiagnostics[0].Root) != folder || lib.RootDiagnostics[0].Reason != "unreadable" {
				t.Fatalf("want one unreadable folder warning: %+v", lib.RootDiagnostics)
			}
			if svc.cache.published != nil || svc.cache.lastSnapshot != nil {
				t.Fatal("unreadable dependency scan was published")
			}
		})
	}
}

func TestSavedParentFileIsMissingNotUnreadable(t *testing.T) {
	for _, alias := range []bool{false, true} {
		t.Run(map[bool]string{false: "location", true: "browse"}[alias], func(t *testing.T) {
			root := realTempDir(t)
			parent := filepath.Join(root, "parent")
			writeFile(t, parent, []byte("not a folder"))
			path := filepath.Join(parent, "sample.vcf")
			reg := RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(path): {Location: path}}}
			if alias {
				reg.Visibility = nil
				reg.Assignments = map[string]RegistryAssignment{PathID(path): {Root: PathID(root), Path: "parent/sample.vcf", Location: path, Person: "person", Name: "Alice", Fingerprint: "unused"}}
			}
			registry := filepath.Join(realTempDir(t), "library.json")
			raw, _ := json.Marshal(reg)
			writeFile(t, registry, raw)
			svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry})
			defer svc.Close()
			useSettledObservationClock(svc)
			lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if len(lib.RootDiagnostics) != 0 || svc.cache.published == nil {
				t.Fatalf("stale path treated as unreadable: %+v", lib.RootDiagnostics)
			}
		})
	}
}
func TestSavedOnlineStatusFailureDoesNotWarnAboutFolder(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, ".hidden", "sample.vcf")
	writeFile(t, path, []byte(retryVCFHeader))
	registry := filepath.Join(realTempDir(t), "library.json")
	raw, _ := json.Marshal(RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(path): {Location: path}}})
	writeFile(t, registry, raw)
	svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry, IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
		if p == path {
			f, err := os.Open(root)
			if err != nil {
				return false, err
			}
			_ = f.Close()
			_, err = f.Stat()
			return false, err
		}
		return false, nil
	}})
	defer svc.Close()
	useSettledObservationClock(svc)
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(lib.RootDiagnostics) != 0 || svc.cache.published == nil || retryFile(t, lib, path).Status != StatusOnlineOnly {
		t.Fatalf("online-only fallback changed: %+v", lib)
	}
}

func assertMissingCatalogDependency(t *testing.T, path string) {
	t.Helper()
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", GenomeConfigFileName), []byte("[entry]\nname='Alice'\nkind='genome'\n[[files]]\nrole='vcf'\npath='"+filepath.ToSlash(path)+"'\n"))
	svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root})
	defer svc.Close()
	useSettledObservationClock(svc)
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(lib.RootDiagnostics) != 0 || svc.cache.published == nil {
		t.Fatalf("missing or refused catalog location blocked publication: diagnostics=%+v", lib.RootDiagnostics)
	}
}
