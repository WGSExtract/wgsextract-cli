package library

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestCatalogRegistryWriteFailure(t *testing.T) {
	for _, op := range []string{"create", "edit", "remove", "primary", "hide", "origin", "move", "register", "move-new"} {
		t.Run(op, func(t *testing.T) {
			ctx := t.Context()
			opts, root, src, dst := ownershipFixture(t, true)
			writeFile(t, opts.RegistryPath, []byte(`{"revision":"before"}`))
			before := map[string][]byte{}
			for _, path := range []string{src, dst, opts.RegistryPath} {
				data, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				before[path] = data
			}
			svc := NewService(opts)
			defer svc.Close()
			lib, err := svc.Snapshot(ctx, SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			// A directory cannot be acquired or reclaimed as a registry lock.
			// Reads and the independent catalog saves still succeed.
			lock := filepath.Join(filepath.Dir(opts.RegistryPath), ".library.json.lock")
			if err := os.Mkdir(lock, 0700); err != nil {
				t.Fatal(err)
			}
			alice := PathID(filepath.Dir(src))
			file := PathID(filepath.Join(root, "sample.vcf"))
			switch op {
			case "create":
				_, err = svc.CreatePerson(ctx, CreatePersonRequest{Version: lib.Version, Name: "Carol"})
			case "edit":
				_, err = svc.EditPerson(ctx, alice, EditPersonRequest{Version: lib.Version, Name: "After"})
			case "remove":
				_, err = svc.RemovePerson(ctx, alice, RemovePersonRequest{Version: lib.Version, Confirmed: true})
			case "primary":
				_, err = svc.SetPrimary(ctx, alice, SetPrimaryRequest{Version: lib.Version, FileID: file})
			case "hide":
				_, err = svc.SetVisibility(ctx, file, lib.Version, true, false)
			case "origin":
				_, err = svc.SetFileOrigin(ctx, file, lib.Version, OriginGenerated)
			case "move-new":
				_, err = svc.MoveFilePerson(ctx, file, MoveFilePersonRequest{Version: lib.Version, Name: "Carol"})
			case "move", "register":
				err = editWithVersion(t, ctx, svc, op, root, PathID(filepath.Dir(dst)), lib.Version)
			}
			if ae, ok := AsAPIError(err); !ok || !strings.Contains(ae.Message, "library.json") {
				t.Fatalf("expected registry lock refusal, got %v", err)
			}
			for path, want := range before {
				if data, err := os.ReadFile(path); err != nil || !bytes.Equal(data, want) {
					t.Errorf("failed registry write changed %s: %s (%v)", path, data, err)
				}
			}
			if _, err := os.Stat(filepath.Join(root, "Carol")); !os.IsNotExist(err) {
				t.Errorf("failed registry write left new person folder: %v", err)
			}
			if err := os.Remove(lock); err != nil {
				t.Fatal(err)
			}
			fresh := NewService(opts)
			defer fresh.Close()
			snap, err := fresh.Snapshot(ctx, SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			person := findPerson(snap, alice)
			if len(snap.People) != 2 || person == nil || person.Name != "Alice" || len(person.Files) != 1 || person.Files[0].ID != file {
				t.Errorf("restart exposed failed edit: %+v", snap.People)
			}
		})
	}
}

func TestCatalogRegistryCancellation(t *testing.T) {
	for _, concurrent := range []bool{false, true} {
		opts, _, src, _ := ownershipFixture(t, true)
		writeFile(t, opts.RegistryPath, []byte(`{"revision":"before"}`))
		want, err := os.ReadFile(src)
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
			if path == opts.RegistryPath && ctx.Err() == nil {
				if data, err := os.ReadFile(src); err == nil && bytes.Contains(data, []byte("After")) {
					cancel()
					if concurrent {
						want = []byte("[entry]\nname='Another editor'\n")
						writeFile(t, src, want)
					}
				}
			}
			return false, nil
		}
		svc := NewService(opts)
		defer svc.Close()
		lib, err := svc.Snapshot(ctx, SnapshotOptions{})
		if err != nil {
			t.Fatal(err)
		}
		receipt, err := svc.EditPerson(ctx, PathID(filepath.Dir(src)), EditPersonRequest{Version: lib.Version, Name: "After"})
		if ctx.Err() == nil || err == nil || receipt != nil {
			t.Fatalf("expected cancelled registry save, got %+v, %v", receipt, err)
		}
		if concurrent {
			if ae, ok := AsAPIError(err); !ok || ae.Code != "catalog_restore_failed" || ae.Reason != "restore_failed" || ae.Path != src {
				t.Errorf("missing recovery guidance: %v", err)
			}
		}
		if data, err := os.ReadFile(src); err != nil || !bytes.Equal(data, want) {
			t.Errorf("incorrect catalog after cancelled registry save: %s (%v)", data, err)
		}
	}
}

func TestCatalogRegistryAtomicReplaceFailure(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root can create files in a read-only directory")
	}
	opts, _, catalog, _ := ownershipFixture(t, true)
	registry := []byte(`{"revision":"before"}`)
	writeFile(t, opts.RegistryPath, registry)
	before, err := os.ReadFile(catalog)
	if err != nil {
		t.Fatal(err)
	}
	state := filepath.Dir(opts.RegistryPath)
	lock := filepath.Join(state, ".library.json.lock")
	var blocked bool
	opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		// Wait until the guarded writer owns the registry lock. The revision
		// check can still read the file; only atomic replacement fails.
		if path == opts.RegistryPath && !blocked {
			if _, err := os.Stat(lock); err == nil {
				data, err := os.ReadFile(catalog)
				if err != nil || !bytes.Contains(data, []byte("After")) {
					t.Fatalf("expected catalog save before registry write: %s (%v)", data, err)
				}
				if runtime.GOOS == "windows" {
					// Go opens without FILE_SHARE_DELETE, preventing rename over it.
					f, err := os.Open(path)
					if err != nil {
						t.Fatal(err)
					}
					t.Cleanup(func() { _ = f.Close() })
				} else {
					if err := os.Chmod(state, 0500); err != nil {
						t.Fatal(err)
					}
					t.Cleanup(func() { _ = os.Chmod(state, 0700) })
				}
				blocked = true
			}
		} else if blocked && path == lock && runtime.GOOS != "windows" {
			// Let the writer release its lock after the failed temp file creation.
			if err := os.Chmod(state, 0700); err != nil {
				t.Fatal(err)
			}
		}
		return false, nil
	}
	svc := NewService(opts)
	defer svc.Close()
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	result, err := svc.EditPerson(t.Context(), PathID(filepath.Dir(catalog)), EditPersonRequest{Version: lib.Version, Name: "After"})
	if ae, ok := AsAPIError(err); !blocked || result != nil || !ok || ae.Code != "registry_save_failed" {
		t.Fatalf("expected a failed registry replacement, got %+v (%v)", result, err)
	}
	for path, want := range map[string][]byte{catalog: before, opts.RegistryPath: registry} {
		if data, err := os.ReadFile(path); err != nil || !bytes.Equal(data, want) {
			t.Errorf("failed registry replacement changed %s: %s (%v)", path, data, err)
		}
	}
}

func TestCatalogHideSecondSaveFailure(t *testing.T) {
	opts, root, alice, bob := ownershipFixture(t, true)
	writeFile(t, bob, []byte("[entry]\nname = 'Bob'\n[[files]]\npath = '../sample.vcf'\nrole = 'vcf'\n"))
	before := map[string][]byte{}
	for _, path := range []string{alice, bob} {
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		before[path] = data
	}
	// The save order is unspecified. When the first writer releases its lock,
	// block the other catalog's lock with a directory, leaving rollback possible.
	const lock = ".genome-config.toml.lock"
	blocked := ""
	opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		if filepath.Base(path) != lock || blocked != "" {
			return false, nil
		}
		first, second := alice, bob
		if filepath.Dir(path) == filepath.Dir(bob) {
			first, second = bob, alice
		}
		data, err := os.ReadFile(first)
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(data, before[first]) {
			blocked = filepath.Join(filepath.Dir(second), lock)
			if err := os.Mkdir(blocked, 0700); err != nil {
				t.Fatal(err)
			}
		}
		return false, nil
	}
	svc := NewService(opts)
	defer svc.Close()
	lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.SetVisibility(t.Context(), PathID(filepath.Join(root, "sample.vcf")), lib.Version, true, false); err == nil || blocked == "" {
		t.Fatalf("second catalog save not blocked: %q (%v)", blocked, err)
	}
	for path, want := range before {
		if data, err := os.ReadFile(path); err != nil || !bytes.Equal(data, want) {
			t.Errorf("failed hide changed %s: %s (%v)", path, data, err)
		}
	}
}

func TestCatalogMoveFailedNewFolderCleanup(t *testing.T) {
	opts, root, _, _ := ownershipFixture(t, true)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	folder := filepath.Join(root, "Carol")
	catalog := filepath.Join(folder, GenomeConfigFileName)
	other := filepath.Join(folder, "other.txt")
	opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
		// Interrupt the first file assignment after the new person was saved.
		if path == catalog && ctx.Err() == nil {
			writeFile(t, other, []byte("keep"))
			cancel()
		}
		return false, nil
	}
	svc := NewService(opts)
	defer svc.Close()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.MoveFilePerson(ctx, PathID(filepath.Join(root, "sample.vcf")), MoveFilePersonRequest{Version: lib.Version, Name: "Carol"})
	if ae, ok := AsAPIError(err); !ok || ae.Code != "ownership_restore_failed" || ae.Path != folder || !strings.Contains(ae.Message, "The change wasn't saved") {
		t.Errorf("expected recovery guidance for the remaining folder: %v", err)
	}
	if _, err := os.Stat(catalog); !os.IsNotExist(err) {
		t.Errorf("unexpected catalog after rollback: %v", err)
	}
	if data, err := os.ReadFile(other); err != nil || string(data) != "keep" {
		t.Errorf("lost unrelated file: %s (%v)", data, err)
	}
}
