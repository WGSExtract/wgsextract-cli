package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestRemovalLocksThroughPartialCommit(t *testing.T) {
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	config := filepath.Join(folder, GenomeConfigFileName)
	settings := filepath.Join(folder, WorkspaceFileName)
	registry := filepath.Join(state, "library.json")
	writeFile(t, config, []byte(`[entry]
name = "Alice"
kind = "genome"
[[files]]
path = "wgse/a.vcf"
role = "vcf"
origin = "generated"
[[files]]
path = "wgse/b.vcf"
role = "vcf"
origin = "generated"
`))
	writeFile(t, settings, []byte(`schema = "wgsextract.sample/1"`))
	writeFile(t, registry, []byte(`{"revision":"initial"}`))
	a, b := filepath.Join(folder, "wgse", "a.vcf"), filepath.Join(folder, "wgse", "b.vcf")
	for _, path := range []string{a, b} {
		writeFile(t, path, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	preview, err := svc.PreviewRemovableOutputs(ctx, PathID(folder))
	if err != nil {
		t.Fatal(err)
	}
	paths := []string{config, settings, registry}
	svc.unlinkOutput = func(file VerifiedFile, roots []string, stamp *FileStamp) error {
		for _, path := range paths {
			dir, err := confined.OpenDirNoFollow(filepath.Dir(path))
			if err != nil {
				t.Fatal(err)
			}
			err = auth.WithConfinedFileLockTimeout(context.Background(), dir, filepath.Base(path), time.Nanosecond, nil, func() error { t.Fatalf("writer admitted during unlink: %s", path); return nil })
			dir.Close()
			if err == nil || !strings.Contains(err.Error(), "timed out") {
				t.Fatalf("missing lock for %s: %v", path, err)
			}
		}
		if err := UnlinkVerifiedFile(file, roots, stamp); err != nil {
			return err
		}
		cancel()
		return nil
	}
	observedCleanup := false
	svc.opts.IsOnlineOnlyPath = func(cleanup context.Context, path string) (bool, error) {
		if ctx.Err() != nil && path == registry {
			observedCleanup = true
			if _, ok := cleanup.Deadline(); !ok || cleanup.Err() != nil {
				t.Error("cleanup must have its own deadline")
			}
			for _, p := range paths {
				if _, err := os.Stat(filepath.Join(filepath.Dir(p), "."+filepath.Base(p)+".lock")); err != nil {
					t.Errorf("lock dropped before registry cleanup: %v", err)
				}
			}
		}
		return false, nil
	}
	result, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{PersonID: PathID(folder), Version: preview.Version, Confirmed: true, FileIDs: []string{PathID(a), PathID(b)}})
	if !errors.Is(err, context.Canceled) || result == nil || !result.RefreshRequired || len(result.Deleted) != 1 || result.Deleted[0] != a || !observedCleanup {
		t.Fatalf("partial commit: %+v cleanup=%v err=%v", result, observedCleanup, err)
	}
	if _, err := os.Stat(b); err != nil {
		t.Fatal(err)
	}
	for _, p := range paths {
		if _, err := os.Stat(filepath.Join(filepath.Dir(p), "."+filepath.Base(p)+".lock")); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("lock not released: %s: %v", p, err)
		}
	}
	data, err := os.ReadFile(config)
	if err != nil || strings.Contains(string(data), "a.vcf") || !strings.Contains(string(data), "b.vcf") {
		t.Fatalf("partial cleanup: %s (%v)", data, err)
	}
}

func TestRemovalLocksRejectSettingsChangeBeforeUnlink(t *testing.T) {
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	settings := filepath.Join(folder, WorkspaceFileName)
	writeFile(t, settings, []byte(`schema = "wgsextract.sample/1"`))
	path := filepath.Join(folder, "wgse", "made.vcf")
	writeFile(t, path, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	ctx := context.Background()
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	changed := false
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, p string) (bool, error) {
		if p == settings && !changed {
			if _, err := os.Stat(filepath.Join(state, ".library.json.lock")); err == nil {
				changed = true
				writeFile(t, settings, []byte("schema = \"wgsextract.sample/1\"\n# changed\n"))
			}
		}
		return false, nil
	}
	svc.unlinkOutput = func(VerifiedFile, []string, *FileStamp) error {
		t.Fatal("unlink admitted after settings change")
		return nil
	}
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{Version: snap.Version, Confirmed: true, FileIDs: []string{PathID(path)}})
	if ae, ok := AsAPIError(err); !changed || !ok || ae.Code != "library_changed" {
		t.Fatalf("settings change=%v error=%v", changed, err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
}

func TestRemovalLocksRefuseReadOnlyRegistryBeforeUnlink(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows read-only attribute")
	}
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	path := filepath.Join(root, "Alice", "wgse", "made.vcf")
	writeFile(t, path, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	registry := filepath.Join(state, "library.json")
	writeFile(t, registry, []byte(`{"revision":"initial"}`))
	if err := os.Chmod(registry, 0o400); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(registry, 0o600)
	ctx := context.Background()
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{Version: snap.Version, Confirmed: true, FileIDs: []string{PathID(path)}})
	if ae, ok := AsAPIError(err); !ok || ae.Code != "registry_save_failed" {
		t.Fatalf("registry check: %v", err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
}
