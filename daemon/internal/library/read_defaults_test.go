package library

import (
	"bytes"
	"context"
	"encoding/json"
	"github.com/pelletier/go-toml/v2"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestReadDefaultsDoNotFillIndependentLanes(t *testing.T) {
	folder := realTempDir(t)
	entry := &MyGenomesEntry{Folder: folder, PrimaryBySlot: map[string]string{}, PrimaryByPathKey: map[string]string{}, OriginByPathKey: map[string]Origin{}, ExcludedPathKeys: map[string]struct{}{}}
	r2 := filepath.Join(folder, "sample_L001_R2.fq")
	r1 := filepath.Join(folder, "sample_L002_R1.fq")
	for _, p := range []string{r2, r1} {
		if err := os.WriteFile(p, []byte("@r\nA\n+\nI\n"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	entry.PrimaryBySlot["fastq_r2"] = r2
	addFileToEntry(entry, CatalogFileRecord{Path: r1, Role: "fastq", Origin: OriginLab})
	if got := entry.PrimaryBySlot["fastq_r1"]; got != "" {
		t.Fatalf("inferred unrelated R1 %s beside saved R2 %s", got, r2)
	}
}

func TestReadDefaultsRegistryRemovalRetainsOtherMate(t *testing.T) {
	reg := &RegistryFile{People: map[string]RegistryPerson{"person": {Primary: map[string]string{"fastq_r1": "first", "fastq_r2": "second"}}}}
	dropFileFromAllRegistryPrimaries("first", reg)
	if got := reg.People["person"].Primary["fastq_r2"]; got != "second" {
		t.Fatalf("removed R2 with R1: %q", got)
	}
}

func TestReadDefaultsSerializationPreservesUnresolvedNetworkChoice(t *testing.T) {
	entry := &MyGenomesEntry{Folder: realTempDir(t), Raw: map[string]any{"fastq_r2": "//unavailable/share/reads_R2.fq"}}
	if got := entry.ToDocument()["fastq_r2"]; got != "//unavailable/share/reads_R2.fq" {
		t.Fatalf("lost unresolved saved choice: %#v", got)
	}
}

func TestReadRegistryMigrationAndRestoreChoices(t *testing.T) {
	// All path names are observations; compatibility must not stat them.
	paths := map[string]string{"a1": "a_L001_R1.fq", "a2": "a_L001_R2.fq", "b1": "b_L002_R1.fq", "b2": "b_L002_R2.fq"}
	cases := []struct {
		name          string
		catalog, edit map[string]string
		conflict      bool
		want          map[string]string
	}{
		{"complete-authoritative", map[string]string{"fastq_r1": paths["a1"], "fastq_r2": paths["a2"]}, map[string]string{"fastq_r1": "b1", "fastq_r2": "b2"}, false, map[string]string{"fastq_r1": paths["b1"], "fastq_r2": paths["b2"]}},
		{"partial-matching", map[string]string{"fastq_r1": paths["a1"]}, map[string]string{"fastq_r2": "a2"}, false, map[string]string{"fastq_r1": paths["a1"], "fastq_r2": paths["a2"]}},
		{"partial-conflicting", map[string]string{"fastq_r1": paths["a1"]}, map[string]string{"fastq_r2": "b2"}, true, nil},
		{"unresolved-member", nil, map[string]string{"fastq_r1": "a1", "fastq_r2": "missing"}, true, nil},
		{"explicit-single", map[string]string{"fastq_r2": paths["b2"]}, map[string]string{"fastq_r1": "a1", "fastq_r2": ""}, false, map[string]string{"fastq_r1": paths["a1"], "fastq_r2": ""}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, supplied, conflict := registryReadOverride(tc.catalog, tc.edit, paths)
			if !supplied || conflict != tc.conflict || !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("got %#v supplied=%v conflict=%v; want %#v conflict=%v", got, supplied, conflict, tc.want, tc.conflict)
			}
		})
	}
	for _, tc := range []struct {
		name, mate string
		catalog    map[string]string
		pending    bool
	}{
		{"held-pair", "a2", nil, false},
		{"held-pair-matching-catalogue", "a2", map[string]string{"fastq_r2": paths["a2"]}, false},
		{"held-pair-conflicting-catalogue", "a2", map[string]string{"fastq_r2": paths["b2"]}, true},
		{"held-mate-unresolved", "missing", nil, true},
	} {
		t.Run("restore-"+tc.name, func(t *testing.T) {
			held := &RemovedPrimaryRecord{PersonID: "person", Slots: []string{"fastq_r1"}, Mate: map[string]string{"fastq_r2": tc.mate}}
			got, pending := restoreRegistryReadDefaults(tc.catalog, nil, held, "a1", paths)
			if pending != tc.pending {
				t.Fatalf("pending=%v, want %v", pending, tc.pending)
			}
			if pending {
				if len(got) != 0 {
					t.Fatalf("partially restored defaults: %#v", got)
				}
			} else if got["fastq_r1"] != "a1" || got["fastq_r2"] != "a2" {
				t.Fatalf("restored %#v", got)
			}
		})
	}
}

func TestReadDefaultsPublicSetAndUnlist(t *testing.T) {
	ctx := context.Background()
	svc, root, _, _ := newMutationTestFixture(t, true, false)
	t.Cleanup(func() { _ = svc.Close() })
	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	made, err := svc.CreatePerson(ctx, CreatePersonRequest{Version: snap.Version, Name: "Reads"})
	if err != nil {
		t.Fatal(err)
	}
	folder := filepath.Join(root, "Reads")
	r1, r2 := filepath.Join(folder, "sample_L001_R1.fq"), filepath.Join(folder, "sample_L001_R2.fq")
	for _, p := range []string{r1, r2, filepath.Join(folder, "sample_L002_R1.fq"), filepath.Join(folder, "sample_L002_R2.fq")} {
		if err := os.WriteFile(p, []byte("@r\nACGT\n+\nIIII\n"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	svc.Invalidate()
	snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	changed, err := svc.SetPrimary(ctx, made.PersonID, SetPrimaryRequest{Version: snap.Version, FileID: PathID(r1), MateFileID: PathID(r2)})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.SetVisibility(ctx, PathID(r1), changed.Version, true, false)
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
	if err != nil {
		t.Fatal(err)
	}
	var document map[string]any
	if err := toml.Unmarshal(data, &document); err != nil {
		t.Fatal(err)
	}
	if _, exists := document["fastq_r1"]; exists {
		t.Fatalf("removed R1 retained: %s", data)
	}
	if document["fastq_r2"] != "sample_L001_R2.fq" {
		t.Fatalf("wrong retained R2: %s", data)
	}
	snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.SetVisibility(ctx, PathID(r1), snap.Version, true, true); err != nil {
		t.Fatal(err)
	}
	snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(folder, "alias_R2.fq")
	if err := os.Link(r1, alias); err != nil {
		t.Fatal(err)
	}
	svc.Invalidate()
	snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.SetPrimary(ctx, made.PersonID, SetPrimaryRequest{Version: snap.Version, FileID: PathID(r1), MateFileID: PathID(alias)}); err == nil {
		t.Fatal("accepted same-file pair")
	}
	after, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Fatal("invalid explicit default changed catalogue")
	}
}

func TestReadDefaultsMigrationFiles(t *testing.T) {
	for _, mode := range []string{"complete", "matching", "conflicting", "unresolved"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			folder := filepath.Join(root, "Person")
			if err := os.Mkdir(folder, 0700); err != nil {
				t.Fatal(err)
			}
			a1, a2, b1, b2 := filepath.Join(folder, "s_L001_R1.fq"), filepath.Join(folder, "s_L001_R2.fq"), filepath.Join(folder, "s_L002_R1.fq"), filepath.Join(folder, "s_L002_R2.fq")
			for _, p := range []string{a1, a2, b1, b2} {
				if err := os.WriteFile(p, []byte("@r\nA\n+\nI\n"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			document := map[string]any{"entry": map[string]any{"name": "Person", "kind": "genome"}, "fastq_r1": a1}
			before, err := toml.Marshal(document)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(folder, GenomeConfigFileName), before, 0600); err != nil {
				t.Fatal(err)
			}
			edits := map[string]string{"fastq_r2": PathID(a2)}
			if mode == "conflicting" {
				edits["fastq_r2"] = PathID(b2)
			}
			if mode == "complete" {
				edits = map[string]string{"fastq_r1": PathID(b1), "fastq_r2": PathID(b2)}
			}
			if mode == "unresolved" {
				edits = map[string]string{"fastq_r1": PathID(b1), "fastq_r2": PathID(filepath.Join(folder, "missing.fq"))}
			}
			reg := RegistryFile{Revision: newHexToken16(), People: map[string]RegistryPerson{PathID(folder): {Primary: edits}}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{}}
			regPath := filepath.Join(root, "registry.json")
			data, err := json.Marshal(reg)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(regPath, data, 0600); err != nil {
				t.Fatal(err)
			}
			migrateLegacyRegistryToMyGenomes(context.Background(), root, regPath, nil)
			after, err := os.ReadFile(filepath.Join(folder, GenomeConfigFileName))
			if err != nil {
				t.Fatal(err)
			}
			var got map[string]any
			if err := toml.Unmarshal(after, &got); err != nil {
				t.Fatal(err)
			}
			stored := ReadRegistryFile(context.Background(), regPath, nil)
			if stored.File == nil {
				t.Fatal("lost registry")
			}
			if mode == "conflicting" || mode == "unresolved" {
				if got["fastq_r1"] != a1 && got["fastq_r1"] != "s_L001_R1.fq" {
					t.Fatalf("changed catalogue choice: %#v", got)
				}
				if _, exists := got["fastq_r2"]; exists {
					t.Fatal("partially migrated R2")
				}
				if !reflect.DeepEqual(stored.File.People[PathID(folder)].Primary, edits) {
					t.Fatal("lost unresolved registry fields")
				}
				person := LibraryPerson{ID: PathID(folder), Files: []LibraryFile{{ID: PathID(a1)}}}
				overlay := &MyGenomesEntry{PrimaryBySlot: map[string]string{"fastq_r1": a1}, PrimaryByPathKey: map[string]string{PathKey(a1): "fastq_r1"}}
				locations := map[string]string{PathID(a1): a1, PathID(a2): a2, PathID(b1): b1, PathID(b2): b2}
				applyPrimaryMarks(&person, overlay, stored.File, locations)
				if !person.ReadDefaultsUnresolved || !person.Files[0].Primary {
					t.Fatal("missing diagnostic or changed catalogue mark")
				}
			} else {
				want1, want2 := "s_L001_R1.fq", "s_L001_R2.fq"
				if mode == "complete" {
					want1, want2 = "s_L002_R1.fq", "s_L002_R2.fq"
				}
				if got["fastq_r1"] != want1 || got["fastq_r2"] != want2 {
					t.Fatalf("wrong coupled migration: %#v", got)
				}
				if len(stored.File.People[PathID(folder)].Primary) != 0 {
					t.Fatal("registry choice not migrated together")
				}
			}
		})
	}
}

func TestReadDefaultsPublicRegistryRestore(t *testing.T) {
	for _, mode := range []string{"unchanged", "conflicting", "unavailable"} {
		t.Run(mode, func(t *testing.T) {
			ctx := context.Background()
			svc, root, state, _ := newMutationTestFixture(t, false, false)
			t.Cleanup(func() { _ = svc.Close() })
			folder := filepath.Join(root, "Alice")
			if err := os.Mkdir(folder, 0700); err != nil {
				t.Fatal(err)
			}
			a1, a2, b2 := filepath.Join(folder, "s_L001_R1.fq"), filepath.Join(folder, "s_L001_R2.fq"), filepath.Join(folder, "s_L002_R2.fq")
			for _, p := range []string{a1, a2, b2} {
				if err := os.WriteFile(p, []byte("@r\nACGT\n+\nIIII\n"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			personID := PathID(folder)
			registryPath := filepath.Join(state, "library.json")
			store := func(reg *RegistryFile) {
				reg.Revision = newHexToken16()
				data, err := json.Marshal(reg)
				if err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(registryPath, data, 0600); err != nil {
					t.Fatal(err)
				}
				svc.Invalidate()
			}
			store(&RegistryFile{People: map[string]RegistryPerson{personID: {Primary: map[string]string{"fastq_r1": PathID(a1), "fastq_r2": PathID(a2)}}}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{}})
			snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := svc.SetVisibility(ctx, PathID(a1), snap.Version, true, false); err != nil {
				t.Fatal(err)
			}
			reg := ReadRegistryFile(ctx, registryPath, nil).File
			if reg == nil {
				t.Fatal("missing registry")
			}
			held := reg.Visibility[PathID(a1)].Primary
			if held == nil || held.Mate["fastq_r2"] != PathID(a2) {
				t.Fatal("mate was not retained")
			}
			if mode == "conflicting" {
				edit := reg.People[personID]
				edit.Primary["fastq_r2"] = PathID(b2)
				reg.People[personID] = edit
			}
			if mode == "unavailable" {
				if err := os.Remove(a2); err != nil {
					t.Fatal(err)
				}
			}
			store(reg)
			snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := svc.SetVisibility(ctx, PathID(a1), snap.Version, true, true); err != nil {
				t.Fatal(err)
			}
			reg = ReadRegistryFile(ctx, registryPath, nil).File
			if reg == nil {
				t.Fatal("lost registry")
			}
			if mode == "unchanged" {
				if reg.People[personID].Primary["fastq_r1"] != PathID(a1) || reg.People[personID].Primary["fastq_r2"] != PathID(a2) {
					t.Fatal("pair not restored together")
				}
			} else {
				if reg.People[personID].Primary["fastq_r1"] != "" {
					t.Fatal("mixed restored read with another/unavailable mate")
				}
				if reg.Visibility[PathID(a1)].Hidden || reg.Visibility[PathID(a1)].Primary == nil {
					t.Fatal("unresolved restoration was discarded or file remained hidden")
				}
				snap, err = svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
				if err != nil {
					t.Fatal(err)
				}
				person := findPerson(snap, personID)
				if person == nil || !person.ReadDefaultsUnresolved {
					t.Fatal("missing restore diagnostic")
				}
			}
		})
	}
}
