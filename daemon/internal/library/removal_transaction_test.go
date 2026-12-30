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
	paths := []string{config, registry}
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

const removalVCF = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"

func TestRemovalUnwritableNonparticipants(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX directory permissions")
	}
	svc, root, _, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	other := filepath.Join(root, "Bob")
	writeFile(t, filepath.Join(other, GenomeConfigFileName), []byte("[entry]\nname='Bob'\n"))
	output := filepath.Join(root, "Alice", "wgse", "made.vcf")
	writeFile(t, output, []byte(removalVCF))
	for _, dir := range []string{root, other} {
		if err := os.Chmod(dir, 0555); err != nil {
			t.Fatal(err)
		}
		defer os.Chmod(dir, 0755)
	}
	snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.DeleteOutputs(t.Context(), DeleteOutputsRequest{Version: snap.Version, Confirmed: true, FileIDs: []string{PathID(output)}}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(output); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("generated output not removed")
	}
}

func TestRemovalAccessOnlyMetadata(t *testing.T) {
	for _, origin := range []string{"none", "lab", "generated", "online"} {
		t.Run(origin, func(t *testing.T) {
			base := realTempDir(t)
			root := filepath.Join(base, "data")
			mg := filepath.Join(root, "genomes")
			person := filepath.Join(mg, "Alice")
			folder := filepath.Join(root, "external")
			path := filepath.Join(folder, "made.vcf")
			writeFile(t, path, []byte(removalVCF))
			writeFile(t, filepath.Join(folder, WorkspaceFileName), []byte(`schema = "wgsextract.sample/1"`))
			writeFile(t, filepath.Join(person, GenomeConfigFileName), []byte("[entry]\nname='Alice'\n[[files]]\npath='../../external/made.vcf'\nrole='vcf'\norigin='generated'\n"))
			external := filepath.Join(folder, GenomeConfigFileName)
			opts := Options{AllowedRoots: []string{root}, AllowedRootsAccessOnly: true, MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"), AllowDestructive: true}
			switch origin {
			case "online":
				writeFile(t, external, []byte("[entry]\nname='External'\n"))
				opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) { return path == external, nil }
			case "lab", "generated":
				writeFile(t, external, []byte("[entry]\nname='External'\n[[files]]\npath='made.vcf'\nrole='vcf'\norigin='"+origin+"'\n"))
			}
			svc := NewService(opts)
			defer svc.Close()
			snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			_, err = svc.DeleteOutputs(t.Context(), DeleteOutputsRequest{Version: snap.Version, Confirmed: true, FileIDs: []string{PathID(path)}})
			if origin == "online" {
				if ae, ok := AsAPIError(err); !ok || ae.Code != "provenance_incomplete" || !strings.Contains(ae.Message, "delete") || strings.Contains(ae.Message, "assign") {
					t.Fatalf("expected deletion-specific online error: %v", err)
				}
				if _, err := os.Stat(path); err != nil {
					t.Fatal(err)
				}
				return
			}
			if origin == "lab" {
				if ae, ok := AsAPIError(err); !ok || ae.Code != defaultLibraryPolicy.LabFileProtectedCode() {
					t.Fatalf("unscanned lab file: %v", err)
				}
				if _, err := os.Stat(path); err != nil {
					t.Fatal(err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if origin == "generated" {
				if data, err := os.ReadFile(external); err != nil || strings.Contains(string(data), "made.vcf") {
					t.Fatalf("stale external catalog: %s (%v)", data, err)
				}
			}
		})
	}
}

func TestRemovalExpiredCleanupStillRollsBack(t *testing.T) {
	svc, root, _, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	path := filepath.Join(folder, GenomeConfigFileName)
	before := "[entry]\nname='Alice'\n"
	writeFile(t, path, []byte(before))
	ctx := t.Context()
	inv, err := svc.scanForMutationLocked(ctx)
	if err != nil {
		t.Fatal(err)
	}
	inv, release, err := svc.lockRemoval(ctx, inv, nil, PathID(folder), true)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	entry := inv.catalogByFolder[PathKey(folder)]
	entry.Removed = true
	if err := inv.saveCatalog(ctx, entry); err != nil {
		t.Fatal(err)
	}
	expired, cancel := context.WithDeadline(ctx, time.Now().Add(-time.Second))
	defer cancel()
	inv.isOnlineOnly = func(ctx context.Context, p string) (bool, error) {
		if p == path {
			if _, ok := ctx.Deadline(); !ok || ctx.Err() != nil {
				t.Error("rollback has no independent live deadline")
			}
		}
		return false, nil
	}
	if err := inv.rollbackCatalogs(expired, context.DeadlineExceeded); !errors.Is(err, context.DeadlineExceeded) {
		t.Error(err)
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != before {
		t.Fatalf("rollback left person removed: %s (%v)", got, err)
	}
}

func TestRemovalNewOwnershipAfterPlanning(t *testing.T) {
	for _, mode := range []string{"absent ancestor", "unrelated catalog", "same stamp", "late lab alias"} {
		t.Run(mode, func(t *testing.T) {
			svc, root, _, _ := newMutationTestFixture(t, true, true)
			defer svc.Close()
			output := filepath.Join(root, "Alice", "wgse", "made.vcf")
			writeFile(t, output, []byte(removalVCF))
			folder := filepath.Join(root, "Bob")
			if mode == "absent ancestor" {
				folder = filepath.Dir(output)
			}
			catalog := filepath.Join(folder, GenomeConfigFileName)
			if mode == "late lab alias" {
				writeFile(t, catalog, []byte("[entry]\nname='Bob'\n[[files]]\nrole='vcf'\norigin='lab'\npath='lab.vcf'\n"))
			} else if mode != "absent ancestor" {
				writeFile(t, catalog, []byte("[entry]\nname='Bob'\n"))
			}
			ctx := t.Context()
			inv, err := svc.scanForMutationLocked(ctx)
			if err != nil {
				t.Fatal(err)
			}
			ids := []string{PathID(output)}
			inv, release, err := svc.lockRemoval(ctx, inv, ids, "", false)
			if err != nil {
				t.Fatal(err)
			}
			defer release()
			if _, err := os.Stat(filepath.Join(folder, "."+GenomeConfigFileName+".lock")); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("unrelated catalog locked")
			}
			verified, err := VerifyRegularFileInRoots(output, inv.normRoots)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "late lab alias" {
				if err := os.Link(output, filepath.Join(folder, "lab.vcf")); err != nil {
					t.Fatal(err)
				}
			} else {
				writeFile(t, catalog, []byte("[entry]\nname='Bob'\n[[files]]\nrole='vcf'\norigin='lab'\npath='"+filepath.ToSlash(output)+"'\n"))
			}
			if mode == "same stamp" {
				// Simulate a filesystem reporting the same metadata for the new contents.
				changed, err := VerifyRegularFileInRoots(catalog, inv.normRoots)
				if err != nil {
					t.Fatal(err)
				}
				input := inv.removalInputs[PathKey(catalog)]
				input.stamp = &changed.Stamp
				inv.removalInputs[PathKey(catalog)] = input
			}
			err = svc.cancellableUnlink(ctx, inv)(verified, inv.normRoots, &verified.Stamp)
			if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
				t.Fatalf("new claim not rejected: %v", err)
			}
			if _, err := os.Stat(output); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestRemovalRefreshDoesNotInheritCleanupDeadline(t *testing.T) {
	svc, root, state, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	output := filepath.Join(folder, "wgse", "made.vcf")
	writeFile(t, output, []byte(removalVCF))
	config := filepath.Join(folder, GenomeConfigFileName)
	writeFile(t, config, []byte("[entry]\nname='Alice'\n"))
	registry := filepath.Join(state, "library.json")
	before := `{"revision":"initial"}`
	writeFile(t, registry, []byte(before))
	ctx := context.Background()
	pid := PathID(folder)
	preview, err := svc.PreviewRemovableOutputs(ctx, pid)
	if err != nil {
		t.Fatal(err)
	}
	refreshed := false
	svc.opts.IsOnlineOnlyPath = func(ctx context.Context, path string) (bool, error) {
		if path == registry {
			data, err := os.ReadFile(registry)
			if err != nil {
				return false, err
			}
			if string(data) != before {
				refreshed = true
				if _, ok := ctx.Deadline(); ok {
					t.Error("refresh inherited write deadline")
				}
			}
		}
		return false, nil
	}
	_, err = svc.RemovePerson(ctx, pid, RemovePersonRequest{Version: preview.Version, Confirmed: true, DeleteOutputs: true, DeleteFileIDs: []string{PathID(output)}})
	if err != nil || !refreshed {
		t.Fatalf("refresh=%v err=%v", refreshed, err)
	}
}

func TestRemovalAccessOnlyPreviewSubset(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "data")
	mg := filepath.Join(root, "genomes")
	folder := filepath.Join(mg, "Alice")
	output := filepath.Join(folder, "wgse", "made.vcf")
	writeFile(t, output, []byte(removalVCF))
	external := filepath.Join(root, "external", "lab.vcf")
	writeFile(t, external, []byte(removalVCF))
	writeFile(t, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname='Alice'\n[[files]]\npath='../../external/lab.vcf'\nrole='vcf'\norigin='generated'\n"))
	writeFile(t, filepath.Join(filepath.Dir(external), GenomeConfigFileName), []byte("[entry]\nname='Lab'\n[[files]]\npath='lab.vcf'\nrole='vcf'\norigin='lab'\n"))
	svc := NewService(Options{AllowedRoots: []string{root}, AllowedRootsAccessOnly: true, MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"), AllowDestructive: true})
	defer svc.Close()
	pid := PathID(folder)
	ctx := t.Context()
	preview, err := svc.PreviewRemovableOutputs(ctx, pid)
	if err != nil || len(preview.Files) != 1 || preview.Files[0].ID != PathID(output) {
		t.Fatalf("expected only the generated output: %+v (%v)", preview, err)
	}
	if _, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{PersonID: pid, Version: preview.Version, Confirmed: true, FileIDs: []string{PathID(output)}}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(external); err != nil {
		t.Fatalf("external original removed: %v", err)
	}
}

// A second spelling of a folder can name either the same folder (default
// macOS) or a different folder whose file is a hard link (case-sensitive).
func TestRemovalCatalogParentCase(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows normalizes path keys before acquiring locks")
	}
	base := realTempDir(t)
	root := filepath.Join(base, "data")
	mg := filepath.Join(root, "genomes")
	lower, upper := filepath.Join(mg, "Alice"), filepath.Join(root, "Genomes", "Alice")
	output := filepath.Join(upper, "wgse", "made.vcf")
	original := filepath.Join(lower, "wgse", "made.vcf")
	writeFile(t, original, []byte(removalVCF))
	catalog := []byte("[entry]\nname='Alice'\n[[files]]\npath='wgse/made.vcf'\nrole='vcf'\norigin='generated'\n")
	writeFile(t, filepath.Join(lower, GenomeConfigFileName), catalog)
	_, err := os.Stat(upper)
	distinct := errors.Is(err, os.ErrNotExist)
	if distinct {
		if err := os.MkdirAll(filepath.Dir(output), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Link(original, output); err != nil {
			t.Fatal(err)
		}
		writeFile(t, filepath.Join(upper, GenomeConfigFileName), catalog)
	} else if err != nil {
		t.Fatal(err)
	}
	t.Logf("case-sensitive parent names: %t", distinct)
	// The scanned catalog uses the lower spelling. Bob points at the other
	// spelling, which removal must also inspect for ownership.
	writeFile(t, filepath.Join(mg, "Bob", GenomeConfigFileName), []byte("[entry]\nname='Bob'\n[[files]]\npath='../../Genomes/Alice/wgse/made.vcf'\nrole='vcf'\norigin='generated'\n"))
	svc := NewService(Options{AllowedRoots: []string{root}, AllowedRootsAccessOnly: true, MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"), AllowDestructive: true})
	defer svc.Close()
	snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	svc.unlinkOutput = func(file VerifiedFile, roots []string, stamp *FileStamp) error {
		for _, dir := range []string{lower, upper} {
			if _, err := os.Stat(filepath.Join(dir, "."+GenomeConfigFileName+".lock")); err != nil {
				t.Fatal(err)
			}
		}
		return UnlinkVerifiedFile(file, roots, stamp)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	result, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{Version: snap.Version, Confirmed: true, FileIDs: []string{PathID(output)}})
	if err != nil || result.RefreshRequired || len(result.Deleted) != 1 {
		t.Fatalf("removal through alternate spelling: %+v, %v", result, err)
	}
	if _, err := os.Stat(output); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("selected output remains: %v", err)
	}
	if distinct {
		if _, err := os.Stat(original); err != nil {
			t.Fatal(err)
		}
	}
	for _, dir := range []string{lower, upper} {
		if _, err := os.Stat(filepath.Join(dir, "."+GenomeConfigFileName+".lock")); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("lock left behind: %v", err)
		}
	}
}

// The scanned catalog names its own output through an absolute alternate
// spelling. The access-only walk therefore reads the same catalog twice.
func TestRemovePersonAbsoluteCatalogAlias(t *testing.T) {
	for _, name := range []string{"identical", "conflicting", "partial conflict", "retained path conflict"} {
		t.Run(name, func(t *testing.T) {
			base := realTempDir(t)
			root := filepath.Join(base, "data")
			mg := filepath.Join(root, "genomes")
			folder := filepath.Join(mg, "Alice")
			alternate := filepath.Join(root, "Genomes", "Alice")
			writeFile(t, filepath.Join(folder, "wgse", "made.vcf"), []byte(removalVCF))
			if _, err := os.Stat(alternate); errors.Is(err, os.ErrNotExist) || PathKey(folder) == PathKey(alternate) {
				t.Skip("requires case aliases with distinct Library path keys")
			} else if err != nil {
				t.Fatal(err)
			}
			output := filepath.Join(alternate, "wgse", "made.vcf")
			catalog := filepath.Join(folder, GenomeConfigFileName)
			before := "[entry]\nname='Alice'\n[[files]]\npath='" + filepath.ToSlash(output) + "'\nrole='vcf'\norigin='generated'\n"
			switch name {
			case "retained path conflict":
				// One view would rewrite the retained absolute path as a relative path.
				keep := filepath.Join(alternate, "wgse", "keep.vcf")
				writeFile(t, keep, []byte(removalVCF))
				before += "[[files]]\npath='" + filepath.ToSlash(keep) + "'\nrole='vcf'\norigin='generated'\n"
			case "conflicting", "partial conflict":
				// Only one spelling resolves the relative record to the selected path.
				before += "[[files]]\npath='wgse/made.vcf'\nrole='vcf'\norigin='generated'\n"
			}
			writeFile(t, catalog, []byte(before))
			svc := NewService(Options{AllowedRoots: []string{root}, AllowedRootsAccessOnly: true, MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"), AllowDestructive: true})
			defer svc.Close()
			ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
			defer cancel()
			pid := PathID(folder)
			preview, err := svc.PreviewRemovableOutputs(ctx, pid)
			if err != nil {
				t.Fatal(err)
			}
			ids := []string{PathID(output)}
			if name == "partial conflict" {
				// Both views would be empty after both unlinks but would disagree after just the first.
				ids = append(ids, PathID(filepath.Join(folder, "wgse", "made.vcf")))
			}
			result, err := svc.RemovePerson(ctx, pid, RemovePersonRequest{Version: preview.Version, Confirmed: true, DeleteOutputs: true, DeleteFileIDs: ids})
			got, readErr := os.ReadFile(catalog)
			if readErr != nil {
				t.Fatal(readErr)
			}
			_, statErr := os.Stat(output)
			if name != "identical" {
				if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" || result != nil || statErr != nil || string(got) != before {
					t.Fatalf("conflict must stop before unlink: result=%+v err=%v output=%v catalog=%s", result, err, statErr, got)
				}
				return
			}
			if err != nil || result == nil || result.RefreshRequired || len(result.Deleted) != 1 || result.Deleted[0] != output {
				t.Fatalf("remove person: result=%+v err=%v output=%v catalog=%s", result, err, statErr, got)
			}
			if !errors.Is(statErr, os.ErrNotExist) || !strings.Contains(string(got), "removed = true") || strings.Contains(string(got), "made.vcf") {
				t.Fatalf("removal not persisted: output=%v catalog=%s", statErr, got)
			}
		})
	}
}

func TestRemovalCatalogViewsShareReplacementStamp(t *testing.T) {
	svc, root, _, _ := newMutationTestFixture(t, true, true)
	defer svc.Close()
	folder := filepath.Join(root, "Alice")
	output := filepath.Join(folder, "wgse", "made.vcf")
	writeFile(t, output, []byte(removalVCF))
	writeFile(t, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname='Alice'\n[[files]]\npath='wgse/made.vcf'\nrole='vcf'\norigin='generated'\n"))
	ctx := t.Context()
	inv, err := svc.scanForMutationLocked(ctx)
	if err != nil {
		t.Fatal(err)
	}
	inv, release, err := svc.lockRemoval(ctx, inv, []string{PathID(output)}, "", false)
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	first := inv.catalogByFolder[PathKey(folder)]
	dir := inv.catalogLock(first)
	// Exercise two independent parses of the same locked input even on
	// case-sensitive filesystems. Put the person view second.
	other, before := ReadGenomeConfigConfined(ctx, dir, folder, inv.isOnlineOnly)
	if other.Entry == nil || before == nil {
		t.Fatal("missing second catalog view")
	}
	inv.allOverlays = []*MyGenomesEntry{other.Entry, first}
	if err := inv.checkCatalogAliases([]string{PathKey(output)}); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(output); err != nil {
		t.Fatal(err)
	}
	if err := inv.reconcileDeletedOutputs(ctx, []string{output}); err != nil {
		t.Fatal(err)
	}
	_, saved := ReadGenomeConfigConfined(ctx, dir, folder, inv.isOnlineOnly)
	if saved == nil || sameOptionalStamp(before, saved) {
		t.Fatal("catalog was not replaced")
	}
	for _, view := range inv.allOverlays {
		if !sameOptionalStamp(saved, view.ConfigStamp) || len(view.Files) != 0 {
			t.Fatal("catalog view still refers to the old file")
		}
	}
}
