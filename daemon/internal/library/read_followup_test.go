package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/pelletier/go-toml/v2"
)

func TestReadFollowupRegisterPairBeyondLimit(t *testing.T) {
	for _, tc := range []struct {
		name, first, second string
		r2First, wantPair   bool
	}{
		{"r1-first", "z_R1.fq", "z_R2.fq", false, true},
		{"r2-first", "z_R1.fq", "z_R2.fq", true, true},
		// Add Genome must send R2 first. Sending R1 alone creates a saved
		// single-end choice that a later numeric repeat must not override.
		{"numeric-r1-saved", "z_1_val_1.fq", "z_2_val_2.fq", false, false},
		{"numeric-r2-first", "z_1_val_1.fq", "z_2_val_2.fq", true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := filepath.Join(realTempDir(t), "people")
			writeFile(t, filepath.Join(root, "a.fq"), []byte("@r\nA\n+\nI\n"))
			r1, r2 := filepath.Join(root, tc.first), filepath.Join(root, tc.second)
			for _, p := range []string{r1, r2} {
				writeFile(t, p, []byte("@r\nA\n+\nI\n"))
			}
			svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: filepath.Join(filepath.Dir(root), "state", "library.json"), MaxFiles: 1})
			defer svc.Close()
			order := []string{r1, r2}
			if tc.r2First {
				order = []string{r2, r1}
			}
			person := ""
			for _, p := range order {
				snap, err := svc.Snapshot(t.Context(), SnapshotOptions{})
				if err != nil {
					t.Fatal(err)
				}
				if !snap.Truncated {
					t.Fatal("fixture did not truncate")
				}
				selection, err := svc.ResolveGenomeSelection(t.Context(), PathID(root), filepath.Base(p))
				if err != nil {
					t.Fatal(err)
				}
				request := RegisterRequest{Version: snap.Version, Root: PathID(root), Path: filepath.Base(p), FileVersion: selection.FileVersion, PersonID: person}
				if person == "" {
					request.Name = "Registered"
				}
				result, err := svc.Register(t.Context(), request)
				if err != nil {
					t.Fatal(err)
				}
				person = result.PersonID
			}
			folder := filepath.Join(root, "Registered")
			data, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
			if err != nil {
				t.Fatal(err)
			}
			var doc map[string]any
			if err := toml.Unmarshal(data, &doc); err != nil {
				t.Fatal(err)
			}
			t.Logf("registered %s then %s: fastq_r1=%v fastq_r2=%v", filepath.Base(order[0]), filepath.Base(order[1]), doc["fastq_r1"], doc["fastq_r2"])
			slots := map[string]string{"fastq_r1": r1}
			if tc.wantPair {
				slots["fastq_r2"] = r2
			} else if _, ok := doc["fastq_r2"]; ok {
				t.Fatalf("overrode saved R1: %s", data)
			}
			for slot, want := range slots {
				value, _ := doc[slot].(string)
				if value == "" || PathKey(resolveCatalogPath(folder, value)) != PathKey(want) {
					t.Fatalf("%s: stored %s", slot, data)
				}
			}
		})
	}
}

func TestReadFollowupLegacyHeldChoicesFollowMigration(t *testing.T) {
	for _, mode := range []string{"reads", "alignment", "visibility-only"} {
		t.Run(mode, func(t *testing.T) {
			for _, batchRestore := range []bool{false, true} {
				if mode == "alignment" && batchRestore {
					continue
				}
				name := "one-at-a-time"
				if batchRestore {
					name = "together"
				}
				t.Run(name, func(t *testing.T) {
					f := newReadReviewFixture(t, false)
					paths := []string{f.a1, f.a2, f.b1, f.b2}
					oldPaths := []string{f.a1, f.a2}
					oldSlots := map[string]string{"fastq_r1": PathID(f.a1), "fastq_r2": PathID(f.a2)}
					wantSlots := map[string]string{"fastq_r1": f.b1, "fastq_r2": f.b2}
					newDefault := SetPrimaryRequest{FileID: PathID(f.b1), MateFileID: PathID(f.b2)}
					if mode == "alignment" {
						oldBAM, newBAM := filepath.Join(f.folder, "old.bam"), filepath.Join(f.folder, "new.bam")
						paths = []string{oldBAM, newBAM}
						oldPaths = []string{oldBAM}
						oldSlots = map[string]string{"alignment": PathID(oldBAM)}
						wantSlots = map[string]string{"alignment": newBAM}
						newDefault = SetPrimaryRequest{FileID: PathID(newBAM)}
					}
					legacy := newHexToken16()
					f.person = legacy
					assignments := map[string]RegistryAssignment{}
					for _, p := range paths {
						writeFile(t, p, []byte("@"+filepath.Base(p)+"\nACGT\n+\nIIII\n"))
						dir, err := os.Open(filepath.Dir(p))
						if err != nil {
							t.Fatal(err)
						}
						fp, _, err := computeBrowseFingerprintWithBuffer(dir, filepath.Base(p), nil)
						_ = dir.Close()
						if err != nil {
							t.Fatal(err)
						}
						assignments[PathID(p)] = RegistryAssignment{Person: legacy, Name: "Imported", Location: p, Fingerprint: fp}
					}
					f.store(t, &RegistryFile{People: map[string]RegistryPerson{legacy: {Name: "Imported", Created: true, Primary: oldSlots}}, Assignments: assignments, Visibility: map[string]RegistryVisEntry{}})
					f.visibility(t, false, oldPaths...)
					held := f.read(t).Visibility[PathID(oldPaths[0])].Primary
					if held == nil || held.PersonID != legacy {
						t.Fatalf("fixture lost legacy held choice: %#v", f.read(t))
					}
					migrateLegacyRegistryToMyGenomes(context.Background(), f.root, f.registry, nil)
					folder := filepath.Join(f.root, "Imported")
					canonical := PathID(folder)
					if mode == "visibility-only" {
						// An older migration removed people/assignments but left held IDs unchanged.
						reg := f.read(t)
						if len(reg.People) != 0 || len(reg.Assignments) != 0 {
							t.Fatalf("fixture still has migration work: %#v", reg)
						}
						for id, vis := range reg.Visibility {
							if vis.Primary != nil {
								vis.Primary.PersonID = legacy
								reg.Visibility[id] = vis
							}
						}
						f.store(t, reg)
						migrateLegacyRegistryToMyGenomes(context.Background(), f.root, f.registry, nil)
					}
					for _, vis := range f.read(t).Visibility {
						if vis.Primary != nil && vis.Primary.PersonID != canonical {
							t.Errorf("held choice still uses legacy ID %s", vis.Primary.PersonID)
						}
					}
					_ = f.svc.Close()
					f.svc = NewService(Options{AllowedRoots: []string{f.root}, MyGenomesRoot: f.root, RegistryPath: f.registry})
					defer f.svc.Close()
					f.person = canonical
					snap := f.snapshot(t)
					newDefault.Version = snap.Version
					if _, err := f.svc.SetPrimary(t.Context(), canonical, newDefault); err != nil {
						t.Fatal(err)
					}
					if batchRestore {
						f.visibility(t, true, oldPaths...)
					} else {
						for _, p := range oldPaths {
							f.visibility(t, true, p)
						}
					}
					migrateLegacyRegistryToMyGenomes(context.Background(), f.root, f.registry, nil)
					data, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
					if err != nil {
						t.Fatal(err)
					}
					var doc map[string]any
					if err := toml.Unmarshal(data, &doc); err != nil {
						t.Fatal(err)
					}
					for slot, want := range wantSlots {
						value, _ := doc[slot].(string)
						if value == "" || PathKey(resolveCatalogPath(folder, value)) != PathKey(want) {
							t.Errorf("old held choice overwrote new %s default: %s", slot, data)
						}
					}
					reg := f.read(t)
					if len(reg.People[legacy].Primary) > 0 || len(reg.People[canonical].Primary) > 0 {
						t.Fatal("old registry choice survived")
					}
				})
			}
		})
	}
}

func TestReadFollowupMovedPendingFileKeepsNewOwnerChoice(t *testing.T) {
	f := newReadReviewFixture(t, false)
	f.seedPair(t)
	f.visibility(t, false, f.a1)
	if err := os.Remove(f.a2); err != nil {
		t.Fatal(err)
	}
	f.svc.Invalidate()
	f.visibility(t, true, f.a1)
	if f.read(t).Visibility[PathID(f.a1)].Primary == nil {
		t.Fatal("fixture lacks pending choice")
	}
	snap := f.snapshot(t)
	moved, err := f.svc.MoveFilePerson(t.Context(), PathID(f.a1), MoveFilePersonRequest{Version: snap.Version, Name: "Bob"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.svc.SetPrimary(t.Context(), moved.PersonID, SetPrimaryRequest{Version: moved.Version, FileID: PathID(f.a1)}); err != nil {
		t.Fatal(err)
	}
	f.visibility(t, false, f.a1)
	held := f.read(t).Visibility[PathID(f.a1)].Primary
	if held == nil || held.PersonID != moved.PersonID {
		t.Fatalf("new owner's choice replaced by stale held choice: %#v", held)
	}
	f.visibility(t, true, f.a1)
	if got := f.read(t).People[moved.PersonID].Primary["fastq_r1"]; got != PathID(f.a1) {
		t.Fatalf("Bob's default not restored: %s", got)
	}
}

func TestReadFollowupCatalogueObservationsKeepScannerBoundaries(t *testing.T) {
	for _, mode := range []string{"regular", "hidden", "archive", "excluded", "file-link", "parent-link", "online-only"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			actual := filepath.Join(root, "data", "s_R1.fq")
			writeFile(t, actual, []byte("@r\nA\n+\nI\n"))
			path := actual
			if mode == "file-link" {
				path = filepath.Join(root, "s_R1.fq")
				if err := os.Symlink(actual, path); err != nil {
					t.Skipf("symlinks unavailable: %v", err)
				}
			}
			if mode == "parent-link" {
				link := filepath.Join(root, "alias")
				if err := os.Symlink(filepath.Dir(actual), link); err != nil {
					t.Skipf("symlinks unavailable: %v", err)
				}
				path = filepath.Join(link, filepath.Base(actual))
			}
			entry := &MyGenomesEntry{Files: []CatalogFileRecord{{Path: path, Role: "fastq", Origin: OriginLab, Hidden: mode == "hidden", Archive: mode == "archive"}}, ExcludedPathKeys: map[string]struct{}{}}
			if mode == "excluded" {
				entry.ExcludedPathKeys[PathKey(path)] = struct{}{}
			}
			inv := &mutationInventory{lib: &Library{Truncated: true}, isOnlineOnly: func(context.Context, string) (bool, error) { return mode == "online-only", nil }}
			observations, err := inv.readObservationsForEntry(t.Context(), entry)
			if err != nil {
				t.Fatal(err)
			}
			got := observations[PathKey(path)]
			if mode == "regular" {
				if got == nil || got.Availability != "available" {
					t.Fatalf("regular file not observed: %#v", got)
				}
			} else if mode == "online-only" {
				if got == nil || got.Availability != "online_only" {
					t.Fatalf("placeholder considered available: %#v", got)
				}
			} else if got != nil {
				t.Fatalf("ineligible catalogue path observed: %#v", got)
			}
		})
	}
}

func TestReadFollowupCatalogueObservationsWithoutMaterialization(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprint(fail), func(t *testing.T) {
			path := filepath.Join(realTempDir(t), "mate_R2.fq")
			writeFile(t, path, []byte("@r\nA\n+\nI\n"))
			entry := &MyGenomesEntry{Files: []CatalogFileRecord{{Path: path, Role: "fastq", Origin: OriginLab}}}
			sentinel := errors.New("cannot disable materialization")
			protected, calls, probes := false, 0, 0
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				calls++
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("unexpected materialization policy: %d", policy)
				}
				if fail {
					return sentinel
				}
				protected = true
				defer func() { protected = false }()
				return fn()
			})()
			inv := &mutationInventory{lib: &Library{Truncated: true}, isOnlineOnly: func(context.Context, string) (bool, error) {
				probes++
				if !protected {
					t.Error("mate metadata probed outside no-materialization scope")
				}
				return false, nil
			}}
			observations, err := inv.readObservationsForEntry(t.Context(), entry)
			if calls != 1 {
				t.Errorf("no-materialization scope calls=%d, want 1", calls)
			}
			if fail {
				if !errors.Is(err, sentinel) || observations != nil || probes != 0 {
					t.Errorf("policy failure not propagated before probing: err=%v observations=%v probes=%d", err, observations, probes)
				}
			} else if err != nil || observations[PathKey(path)] == nil || probes != 1 {
				t.Fatalf("protected observation failed: %v %#v probes=%d", err, observations, probes)
			}
		})
	}
}
