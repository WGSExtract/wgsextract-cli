package library

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

func ownershipEdit(t *testing.T, ctx context.Context, svc *Service, op, root, destID string) error {
	t.Helper()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	return editWithVersion(t, ctx, svc, op, root, destID, lib.Version)
}

func editWithVersion(t *testing.T, ctx context.Context, svc *Service, op, root, destID, version string) error {
	t.Helper()
	if op == "move" {
		_, err := svc.MoveFilePerson(ctx, PathID(filepath.Join(root, "sample.vcf")), MoveFilePersonRequest{Version: version, PersonID: destID})
		return err
	}
	sel, err := svc.ResolveGenomeSelection(ctx, PathID(root), "sample.vcf")
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.Register(ctx, RegisterRequest{Version: version, PersonID: destID, Root: PathID(root), Path: "sample.vcf", FileVersion: sel.FileVersion})
	return err
}

func ownershipFixture(t *testing.T, catalog bool) (Options, string, string, string) {
	t.Helper()
	base := realTempDir(t)
	root := filepath.Join(base, "people")
	src := filepath.Join(root, "Alice", GenomeConfigFileName)
	dst := filepath.Join(root, "Bob", GenomeConfigFileName)
	writeFile(t, filepath.Join(root, "sample.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	writeFile(t, src, []byte("[entry]\nname = \"Alice\"\n[[files]]\npath = \"../sample.vcf\"\nrole = \"vcf\"\n"))
	writeFile(t, dst, []byte("[entry]\nname = \"Bob\"\nnote = \"keep\"\n"))
	opts := Options{AllowedRoots: []string{root}, RegistryPath: filepath.Join(base, "state", "library.json")}
	if catalog {
		opts.MyGenomesRoot = root
	}
	return opts, root, src, dst
}

func TestOwnershipUnrelatedCatalogs(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		for _, catalog := range []bool{false, true} {
			for _, problem := range []string{"none", "malformed", "online", "truncated", "deep"} {
				t.Run(fmt.Sprintf("%s/catalog=%t/%s", op, catalog, problem), func(t *testing.T) {
					opts, root, src, dst := ownershipFixture(t, catalog)
					carol := filepath.Join(root, "Carol", GenomeConfigFileName)
					switch problem {
					case "malformed", "truncated":
						writeFile(t, carol, []byte("[entry\n"))
						if problem == "truncated" {
							opts.MaxFiles = 1
						}
					case "online":
						writeFile(t, carol, []byte("[entry]\nname = \"Carol\"\n"))
						opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) { return path == carol, nil }
					case "deep":
						opts.MaxDepth = 2
						deep := root
						for range 4 {
							deep = filepath.Join(deep, "d")
						}
						writeFile(t, filepath.Join(deep, "unrelated.txt"), nil)
					}
					svc := NewService(opts)
					defer svc.Close()
					destID := PathID(filepath.Dir(dst))
					if err := ownershipEdit(t, t.Context(), svc, op, root, destID); err != nil {
						t.Fatal(err)
					}
					opts.MaxFiles = 0
					full := NewService(opts)
					defer full.Close()
					lib, err := full.Snapshot(t.Context(), SnapshotOptions{})
					if err != nil {
						t.Fatal(err)
					}
					bob := findPerson(lib, destID)
					if bob == nil || len(bob.Files) != 1 || bob.Files[0].Name != "sample.vcf" {
						t.Fatalf("expected Bob to own sample.vcf: %+v", bob)
					}
					data, err := os.ReadFile(src)
					if err != nil || strings.Contains(string(data), "sample.vcf") == catalog {
						t.Fatalf("only catalog-backed edits should release Alice's record: %q, %v", data, err)
					}
				})
			}
		}
	}
}

func TestOwnershipSlowRescan(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		t.Run(op, func(t *testing.T) {
			opts, root, _, dst := ownershipFixture(t, true)
			synctest.Test(t, func(t *testing.T) {
				delayed := false
				opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
					if path == filepath.Join(root, "sample.vcf") && !delayed {
						if _, err := os.Stat(opts.RegistryPath); err == nil {
							delayed = true
							time.Sleep(6 * time.Second)
						}
					}
					return false, nil
				}
				svc := NewService(opts)
				defer svc.Close()
				lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
				if err != nil || lib.Truncated {
					t.Fatalf("expected complete library: %v", err)
				}
				edit := func() error {
					return editWithVersion(t, t.Context(), svc, op, root, PathID(filepath.Dir(dst)), lib.Version)
				}
				if err := edit(); err != nil || !delayed {
					t.Fatalf("expected success after slow final scan (delayed=%t): %v", delayed, err)
				}
				if op == "register" {
					if err := edit(); err != nil {
						t.Fatalf("replay with the original version: %v", err)
					}
				}
			})
		})
	}
}

func TestOwnershipAbandonedRegistryLock(t *testing.T) {
	opts, root, _, dst := ownershipFixture(t, true)
	synctest.Test(t, func(t *testing.T) {
		svc := NewService(opts)
		defer svc.Close()
		lib, err := svc.Snapshot(t.Context(), SnapshotOptions{})
		if err != nil {
			t.Fatal(err)
		}
		lock := filepath.Join(filepath.Dir(opts.RegistryPath), ".library.json.lock")
		writeFile(t, lock, nil)
		if err := os.Chtimes(lock, time.Now(), time.Now()); err != nil {
			t.Fatal(err)
		}
		// The empty lock becomes reclaimable after ten seconds. The exact
		// same request must then be replayable using the original version.
		for range 2 {
			if err := editWithVersion(t, t.Context(), svc, "register", root, PathID(filepath.Dir(dst)), lib.Version); err != nil {
				t.Fatal(err)
			}
		}
	})
}

func TestOwnershipSlowSaves(t *testing.T) {
	for _, scenario := range []string{"transfer", "cancel-restore", "failed-restore"} {
		t.Run(scenario, func(t *testing.T) {
			opts, root, alice, bob := ownershipFixture(t, true)
			writeFile(t, bob, []byte("[entry]\nname = \"Bob\"\n[[files]]\npath = \"../sample.vcf\"\nrole = \"vcf\"\n"))
			carol := filepath.Join(root, "Carol", GenomeConfigFileName)
			writeFile(t, carol, []byte("[entry]\nname = \"Carol\"\n"))
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				// Delay each source save once, or both restores after a conflict.
				conflict := false
				delayed := map[string]bool{}
				opts.IsOnlineOnlyPath = func(probe context.Context, path string) (bool, error) {
					if path != alice && path != bob && path != carol {
						return false, nil
					}
					data, err := os.ReadFile(carol)
					if err != nil || !strings.Contains(string(data), "sample.vcf") {
						return false, nil
					}
					if scenario != "transfer" && path == bob && !conflict {
						conflict = true
						cancel()
						writeFile(t, bob, []byte("[entry]\nname = \"Bob\"\nnote = \"concurrent edit\"\n"))
						if scenario == "failed-restore" {
							writeFile(t, alice, []byte("[entry]\nname = \"Alice\"\nnote = \"keep concurrent edit\"\n"))
						}
					}
					if !delayed[path] && ((scenario == "transfer" && path != carol) || (conflict && path != bob)) {
						delayed[path] = true
						time.Sleep(4 * time.Second)
					}
					return probe.Err() != nil, probe.Err()
				}
				svc := NewService(opts)
				defer svc.Close()
				err := ownershipEdit(t, ctx, svc, "move", root, PathID(filepath.Dir(carol)))
				if len(delayed) != 2 {
					t.Fatalf("expected two slow writes, got %v: %v", delayed, err)
				}
				switch scenario {
				case "transfer":
					if err != nil {
						t.Fatal(err)
					}
				case "cancel-restore":
					if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
						t.Fatalf("expected conflict with successful rollback: %v", err)
					}
				case "failed-restore":
					if ae, ok := AsAPIError(err); !ok || ae.Code != "ownership_restore_failed" || ae.Path != alice ||
						!strings.Contains(ae.Message, alice) || !strings.Contains(ae.Message, "move the file again") {
						t.Fatalf("missing recovery guidance for Alice: %v", err)
					}
				}
				for path, want := range map[string]bool{alice: scenario == "cancel-restore", bob: false, carol: scenario == "transfer"} {
					data, err := os.ReadFile(path)
					if err != nil || strings.Contains(string(data), "sample.vcf") != want ||
						(path == alice && scenario == "failed-restore" && !strings.Contains(string(data), "keep concurrent edit")) {
						t.Errorf("unexpected catalog after %s: %s: %q, %v", scenario, path, data, err)
					}
				}
			})
		})
	}
}

func TestOwnershipRegistrationRootCase(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "data")
	disk := "Genomes"
	if runtime.GOOS != "windows" {
		// Use the same folded spelling on case-sensitive filesystems.
		disk = strings.ToLower(disk)
	}
	mg := filepath.Join(root, "genomes")
	src := filepath.Join(mg, "Alice", GenomeConfigFileName)
	dest := filepath.Join(mg, "Bob", GenomeConfigFileName)
	rel := disk + "/Alice/sample.vcf"
	writeFile(t, filepath.Join(root, filepath.FromSlash(rel)), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	writeFile(t, src, []byte("[entry]\nname = \"Alice\"\n"))
	writeFile(t, dest, []byte("[entry]\nname = \"Bob\"\n"))
	svc := NewService(Options{
		AllowedRoots: []string{root}, AllowedRootsAccessOnly: true,
		MyGenomesRoot: mg, RegistryPath: filepath.Join(base, "state", "library.json"),
	})
	defer svc.Close()
	ctx := t.Context()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	sel, err := svc.ResolveGenomeSelection(ctx, PathID(root), rel)
	if err != nil {
		t.Fatal(err)
	}
	bob := PathID(filepath.Dir(dest))
	req := RegisterRequest{Version: lib.Version, Root: PathID(root), Path: rel, FileVersion: sel.FileVersion, PersonID: bob}
	receipt, err := svc.Register(ctx, req)
	if err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(src); err != nil || !strings.Contains(string(data), "sample.vcf") {
		t.Errorf("Alice's catalog lacks the exclusion: %q, %v", data, err)
	}
	lib, err = svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if p := findPerson(lib, bob); p == nil || len(p.Files) != 1 || p.Files[0].OwnershipConflict || p.Files[0].ID != receipt.FileID {
		t.Fatalf("expected Bob as sole owner: %+v", p)
	}
	if retry, err := svc.Register(ctx, req); err != nil || *retry != *receipt {
		t.Fatalf("expected the same receipt on replay: %+v, %v", retry, err)
	}
}

func TestOwnershipTruncatedNestedRetry(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "people")
	carol := filepath.Join(root, "Carol")
	file := filepath.Join(carol, "sample.vcf")
	alice := filepath.Join(root, "Family", "Alice", GenomeConfigFileName)
	writeFile(t, file, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	writeFile(t, filepath.Join(carol, GenomeConfigFileName), []byte("[entry]\nname = \"Carol\"\n[[files]]\npath = \"sample.vcf\"\nrole = \"vcf\"\n"))
	writeFile(t, filepath.Join(root, "Family", GenomeConfigFileName), []byte("[entry]\nname = \"Family\"\n"))
	writeFile(t, alice, []byte("[entry]\nname = \"Alice\"\n[[files]]\npath = \"../../Carol/sample.vcf\"\nrole = \"vcf\"\n"))
	svc := NewService(Options{
		AllowedRoots: []string{root}, MyGenomesRoot: root,
		RegistryPath: filepath.Join(base, "state", "library.json"), MaxFiles: 1,
	})
	defer svc.Close()
	ctx := t.Context()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil || !lib.Truncated || findPerson(lib, PathID(filepath.Dir(alice))) != nil {
		t.Fatalf("expected truncated list without Alice: %+v, %v", lib, err)
	}
	if p := findPerson(lib, PathID(carol)); p == nil || len(p.Files) != 1 || p.Files[0].OwnershipConflict {
		t.Fatalf("expected only Carol's claim in the displayed list: %+v", p)
	}
	if _, err := svc.MoveFilePerson(ctx, PathID(file), MoveFilePersonRequest{Version: lib.Version, PersonID: PathID(carol)}); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(alice); err != nil || strings.Contains(string(data), "sample.vcf") {
		t.Fatalf("nested catalog still claims the file: %q, %v", data, err)
	}
}

func TestOwnershipTruncatedOverlappingRoots(t *testing.T) {
	opts, root, _, dst := ownershipFixture(t, true)
	nested := filepath.Join(root, "A")
	opts.AllowedRoots = append(opts.AllowedRoots, nested)
	opts.MaxDepth = 2
	deep := filepath.Join(nested, "B", "C", "D")
	catalog := filepath.Join(deep, GenomeConfigFileName)
	writeFile(t, catalog, []byte("[entry]\nname = \"D\"\n[[files]]\npath = \"../../../../sample.vcf\"\nrole = \"vcf\"\n"))
	svc := NewService(opts)
	defer svc.Close()
	ctx := t.Context()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil || !lib.Truncated || findPerson(lib, PathID(deep)) != nil {
		t.Fatalf("expected truncated list without D: %+v, %v", lib, err)
	}
	if err := editWithVersion(t, ctx, svc, "move", root, PathID(filepath.Dir(dst)), lib.Version); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(catalog); err != nil || strings.Contains(string(data), "sample.vcf") {
		t.Fatalf("catalog under overlapping root still claims the file: %q, %v", data, err)
	}
}

func TestOwnershipNestedCatalog(t *testing.T) {
	for _, scenario := range []string{"implicit", "recorded", "malformed-parent", "online-parent", "parent-primary"} {
		t.Run(scenario, func(t *testing.T) {
			base := realTempDir(t)
			root := filepath.Join(base, "people")
			parent := filepath.Join(root, "Family", GenomeConfigFileName)
			child := filepath.Join(root, "Family", "Alice", GenomeConfigFileName)
			file := filepath.Join(filepath.Dir(child), "sample.vcf")
			opts := Options{AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: filepath.Join(base, "state", "library.json")}
			family := "[entry]\nname = \"Family\"\n"
			alice := "[entry]\nname = \"Alice\"\n"
			switch scenario {
			case "recorded":
				alice += "[[files]]\npath = \"sample.vcf\"\nrole = \"vcf\"\n"
			case "malformed-parent":
				family += "excluded = 1\n"
			case "online-parent":
				opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) { return path == parent, nil }
			case "parent-primary":
				family = "vcf = \"Alice/sample.vcf\"\n" + family
			}
			writeFile(t, parent, []byte(family))
			writeFile(t, child, []byte(alice))
			writeFile(t, file, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
			svc := NewService(opts)
			defer svc.Close()
			ctx := t.Context()
			lib, err := svc.Snapshot(ctx, SnapshotOptions{})
			if err != nil || lib.Truncated {
				t.Fatalf("expected complete library: %v", err)
			}
			id := PathID(filepath.Dir(child))
			person := findPerson(lib, id)
			if person == nil || len(person.Files) != 1 || person.Files[0].ID != PathID(file) {
				t.Fatalf("expected Alice to own the nested file: %+v", person)
			}
			if person.Files[0].OwnershipConflict != (scenario == "parent-primary") {
				t.Errorf("unexpected nested ownership conflict: %t", person.Files[0].OwnershipConflict)
			}
			moved, err := svc.MoveFilePerson(ctx, PathID(file), MoveFilePersonRequest{Version: lib.Version, PersonID: id})
			if err != nil {
				t.Fatal(err)
			}
			if scenario == "parent-primary" {
				data, err := os.ReadFile(parent)
				if err != nil || strings.Contains(string(data), "sample.vcf") {
					t.Fatalf("parent's explicit primary not released: %q, %v", data, err)
				}
				return
			}
			if moved.Version != lib.Version {
				t.Error("same-owner move changed the library version")
			}
			for path, want := range map[string]string{parent: family, child: alice} {
				if data, err := os.ReadFile(path); err != nil || string(data) != want {
					t.Errorf("same-owner move rewrote %s: %q, %v", path, data, err)
				}
			}
			if _, err := os.Stat(opts.RegistryPath); !os.IsNotExist(err) {
				t.Errorf("same-owner move created the registry: %v", err)
			}
		})
	}
}

func TestOwnershipRetryAfterFailedRestores(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		t.Run(op, func(t *testing.T) {
			opts, root, alice, bob := ownershipFixture(t, true)
			writeFile(t, bob, []byte("[entry]\nname = \"Bob\"\n[[files]]\npath = \"../sample.vcf\"\nrole = \"vcf\"\n"))
			carol := filepath.Join(root, "Carol", GenomeConfigFileName)
			writeFile(t, carol, []byte("[entry]\nname = \"Carol\"\n"))
			// Lose the share after releasing Alice. Neither Alice nor Carol
			// can be restored, leaving Bob and Carol claiming the same file.
			offline := false
			var offlineMu sync.Mutex
			// Make the first sibling probes meet before accessing offline, so
			// the race regression does not depend on scanner scheduling.
			opts.Workers = 2
			aliceProbed, bobProbed := make(chan struct{}), make(chan struct{})
			var aliceOnce, bobOnce sync.Once
			opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
				switch path {
				case alice:
					aliceOnce.Do(func() { close(aliceProbed); <-bobProbed })
				case bob:
					bobOnce.Do(func() { close(bobProbed); <-aliceProbed })
				}
				// Scanner workers share this simulated connection state.
				offlineMu.Lock()
				defer offlineMu.Unlock()
				if path == bob && !offline {
					data, err := os.ReadFile(alice)
					offline = err == nil && !strings.Contains(string(data), "sample.vcf")
				}
				return offline, nil
			}
			svc := NewService(opts)
			ctx := t.Context()
			destID := PathID(filepath.Dir(carol))
			err := ownershipEdit(t, ctx, svc, op, root, destID)
			svc.Close()
			if ae, ok := AsAPIError(err); !ok || ae.Code != "ownership_restore_failed" ||
				!strings.Contains(ae.Path, alice) || !strings.Contains(ae.Path, carol) {
				t.Fatalf("expected both failed restores: %v", err)
			}

			opts.IsOnlineOnlyPath = nil
			reconnected := NewService(opts)
			defer reconnected.Close()
			checkOwner := func(conflict bool) string {
				t.Helper()
				lib, err := reconnected.Snapshot(ctx, SnapshotOptions{})
				if err != nil {
					t.Fatal(err)
				}
				owner := findPerson(lib, destID)
				if owner == nil || len(owner.Files) != 1 || owner.Files[0].Name != "sample.vcf" {
					t.Fatalf("expected Carol as the displayed owner: %+v", owner)
				}
				wire, err := json.Marshal(owner.Files[0])
				if err != nil || strings.Contains(string(wire), `"ownership_conflict":true`) != conflict {
					t.Errorf("expected ownership conflict %t, got %s: %v", conflict, wire, err)
				}
				return lib.Version
			}
			version := checkOwner(true)
			if err := editWithVersion(t, ctx, reconnected, op, root, destID, version); err != nil {
				t.Fatal(err)
			}
			for path, want := range map[string]bool{alice: false, bob: false, carol: true} {
				data, err := os.ReadFile(path)
				if err != nil || strings.Contains(string(data), "sample.vcf") != want {
					t.Errorf("unexpected claim after retry in %s: %q, %v", path, data, err)
				}
			}
			version = checkOwner(false)
			if err := editWithVersion(t, ctx, reconnected, "move", root, destID, version); err != nil {
				t.Fatal(err)
			}
			if checkOwner(false) != version {
				t.Error("a move to the sole owner should not change the library")
			}
		})
	}
}

func TestOwnershipCanceledProbe(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		t.Run(op, func(t *testing.T) {
			opts, root, _, dst := ownershipFixture(t, true)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			opts.IsOnlineOnlyPath = func(probe context.Context, path string) (bool, error) {
				if path == dst {
					if _, err := os.Stat(filepath.Join(filepath.Dir(dst), "."+GenomeConfigFileName+".lock")); err == nil {
						cancel()
					}
				}
				return probe.Err() != nil, probe.Err()
			}
			svc := NewService(opts)
			defer svc.Close()
			if err := ownershipEdit(t, ctx, svc, op, root, PathID(filepath.Dir(dst))); !errors.Is(err, context.Canceled) {
				t.Fatalf("expected cancellation, got %v", err)
			}
		})
	}
}

func TestOwnershipSecondSourceConflict(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		t.Run(op, func(t *testing.T) {
			opts, root, alice, bob := ownershipFixture(t, true)
			carol := filepath.Join(root, "Carol", GenomeConfigFileName)
			writeFile(t, carol, []byte("[entry]\nname = \"Carol\"\n"))
			file := filepath.Join(root, "Bob", "sample.vcf")
			if err := os.Rename(filepath.Join(root, "sample.vcf"), file); err != nil {
				t.Fatal(err)
			}
			writeFile(t, alice, []byte("[entry]\nname = \"Alice\"\n[[files]]\npath = \"../Bob/sample.vcf\"\nrole = \"vcf\"\n"))
			// Alice claims Bob's file. Race Bob's exclusion after Alice releases it.
			conflict := false
			opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
				if path == bob && !conflict {
					if data, err := os.ReadFile(alice); err == nil && !strings.Contains(string(data), "sample.vcf") {
						conflict = true
						writeFile(t, bob, []byte("[entry]\nname = \"Bob\"\nnote = \"concurrent edit\"\n"))
					}
				}
				return false, nil
			}
			svc := NewService(opts)
			defer svc.Close()
			ctx := t.Context()
			lib, err := svc.Snapshot(ctx, SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			destID := PathID(filepath.Dir(carol))
			if op == "move" {
				_, err = svc.MoveFilePerson(ctx, PathID(file), MoveFilePersonRequest{Version: lib.Version, PersonID: destID})
			} else {
				sel, selErr := svc.ResolveGenomeSelection(ctx, PathID(root), "Bob/sample.vcf")
				if selErr != nil {
					t.Fatal(selErr)
				}
				_, err = svc.Register(ctx, RegisterRequest{Version: lib.Version, PersonID: destID, Root: PathID(root), Path: "Bob/sample.vcf", FileVersion: sel.FileVersion})
			}
			if ae, ok := AsAPIError(err); !conflict || !ok || ae.Code != "library_changed" {
				t.Fatalf("expected a second source conflict: %v", err)
			}
			for path, want := range map[string]bool{alice: true, bob: false, carol: false} {
				data, err := os.ReadFile(path)
				if err != nil || strings.Contains(string(data), "sample.vcf") != want ||
					(path == bob && !strings.Contains(string(data), "concurrent edit")) {
					t.Errorf("unexpected catalog after conflict: %s: %q, %v", path, data, err)
				}
			}
		})
	}
}

func TestOwnershipInterruptedTransfer(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		for _, conflict := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/conflict=%t", op, conflict), func(t *testing.T) {
				opts, root, src, dst := ownershipFixture(t, true)
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				interrupted := false
				opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
					if path == src && !interrupted {
						if data, err := os.ReadFile(dst); err == nil && strings.Contains(string(data), "sample.vcf") {
							interrupted = true
							if conflict {
								original, err := os.ReadFile(src)
								if err != nil {
									t.Fatal(err)
								}
								writeFile(t, src, append(original, []byte("# concurrent edit\n")...))
							} else {
								cancel()
							}
						}
					}
					return false, nil
				}
				svc := NewService(opts)
				defer svc.Close()
				err := ownershipEdit(t, ctx, svc, op, root, PathID(filepath.Dir(dst)))
				if !interrupted {
					t.Fatal("did not reach the source write after the destination")
				}
				if conflict {
					if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
						t.Fatalf("expected a source stamp conflict, got %v", err)
					}
				} else if err != nil {
					t.Fatal(err)
				}
				for path, want := range map[string]bool{src: conflict, dst: !conflict} {
					data, err := os.ReadFile(path)
					if err != nil || strings.Contains(string(data), "sample.vcf") != want ||
						(path == dst && !strings.Contains(string(data), "keep")) ||
						(path == src && conflict && !strings.Contains(string(data), "concurrent edit")) {
						t.Fatalf("unexpected catalog after interruption: %s: %q, %v", path, data, err)
					}
				}
			})
		}
	}
}

// Registry-only edits have a single authoritative assignment write, not a
// pair of catalog writes. Interrupt after reading the registry, before saving.
func TestOwnershipRegistryInterrupted(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		for _, conflict := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/conflict=%t", op, conflict), func(t *testing.T) {
				opts, root, src, dst := ownershipFixture(t, false)
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				want := `{"revision":"original"}`
				writeFile(t, opts.RegistryPath, []byte(want))
				armed, read, interrupted := false, false, false
				opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
					if armed && path == opts.RegistryPath {
						read = true
					}
					if read && !interrupted && path == filepath.Join(root, "sample.vcf") {
						interrupted = true
						if conflict {
							want = `{"revision":"concurrent"}`
							return false, os.WriteFile(opts.RegistryPath, []byte(want), 0o600)
						}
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
				armed = true
				err = editWithVersion(t, ctx, svc, op, root, PathID(filepath.Dir(dst)), lib.Version)
				if !interrupted || err == nil {
					t.Fatalf("expected interrupted registry edit, got %v", err)
				}
				if data, err := os.ReadFile(opts.RegistryPath); err != nil || string(data) != want {
					t.Fatalf("registry changed after interruption: %q, %v", data, err)
				}
				if data, err := os.ReadFile(src); err != nil || !strings.Contains(string(data), "sample.vcf") {
					t.Fatalf("original claim lost: %q, %v", data, err)
				}
			})
		}
	}
}

func TestOwnershipDeadline(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		for _, catalog := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/catalog=%t", op, catalog), func(t *testing.T) {
				opts, root, _, dst := ownershipFixture(t, catalog)
				opts.MaxFiles = 1
				synctest.Test(t, func(t *testing.T) {
					stalled := make(chan struct{})
					opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
						if path == filepath.Dir(dst) {
							<-stalled
						}
						return false, nil
					}
					svc := NewService(opts)
					defer svc.Close()
					err := ownershipEdit(t, t.Context(), svc, op, root, PathID(filepath.Dir(dst)))
					close(stalled)
					synctest.Wait()
					if ae, ok := AsAPIError(err); !ok || ae.Code != "library_truncated" || ae.Reason != "limit" {
						t.Fatalf("expected a bounded ownership check, got %v", err)
					}
				})
				if data, err := os.ReadFile(dst); err != nil || strings.Contains(string(data), "sample.vcf") {
					t.Fatalf("updated destination on timeout: %q, %v", data, err)
				}
				if _, err := os.Stat(opts.RegistryPath); !os.IsNotExist(err) {
					t.Fatalf("updated registry on timeout: %v", err)
				}
			})
		}
	}
}

func BenchmarkOwnershipSupplement(b *testing.B) {
	root := filepath.Join(realTempDir(b), "people")
	for i := range 40 {
		folder := filepath.Join(root, fmt.Sprintf("person-%d", i))
		writeFile(b, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname = \"Synthetic\"\n"))
		for j := range 250 {
			writeFile(b, filepath.Join(folder, "outputs", fmt.Sprintf("file-%d.fastq", j)), []byte("@sample\nACGT\n+\nIIII\n"))
		}
	}
	svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, MaxFiles: 1})
	defer svc.Close()
	inv, err := svc.scanForMutationLocked(b.Context())
	if err != nil || !inv.lib.Truncated {
		b.Fatalf("expected incomplete file scan, got %v", err)
	}
	target := filepath.Join(root, "sample.vcf")
	b.ResetTimer()
	for range b.N {
		check := *inv
		check.catalogByFolder = make(map[string]*MyGenomesEntry)
		check.allOverlays = nil
		if err := svc.completeOwnership(b.Context(), &check, target, ""); err != nil {
			b.Fatal(err)
		}
		if len(check.allOverlays) != 40 {
			b.Fatalf("found %d of 40 catalogs", len(check.allOverlays))
		}
	}
}
