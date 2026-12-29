package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/pelletier/go-toml/v2"
)

type readReviewFixture struct {
	svc                            *Service
	root, folder, registry, person string
	a1, a2, b1, b2                 string
}

func newReadReviewFixture(t *testing.T, catalog bool) readReviewFixture {
	t.Helper()
	svc, root, state, _ := newMutationTestFixture(t, catalog, false)
	t.Cleanup(func() { _ = svc.Close() })
	folder := filepath.Join(root, "MixedCase")
	if err := os.Mkdir(folder, 0700); err != nil {
		t.Fatal(err)
	}
	f := readReviewFixture{svc: svc, root: root, folder: folder, registry: filepath.Join(state, "library.json"), person: PathID(folder), a1: filepath.Join(folder, "s_L001_R1.fq"), a2: filepath.Join(folder, "s_L001_R2.fq"), b1: filepath.Join(folder, "s_L002_R1.fq"), b2: filepath.Join(folder, "s_L002_R2.fq")}
	for _, p := range []string{f.a1, f.a2, f.b1, f.b2} {
		writeFile(t, p, []byte("@r\nACGT\n+\nIIII\n"))
	}
	if catalog {
		f.catalog(t, map[string]any{})
	}
	return f
}
func (f readReviewFixture) catalog(t *testing.T, values map[string]any) {
	t.Helper()
	values["entry"] = map[string]any{"name": "MixedCase", "kind": "genome"}
	data, err := toml.Marshal(values)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(f.folder, GenomeConfigFileName), data)
	f.svc.Invalidate()
}
func (f readReviewFixture) store(t *testing.T, reg *RegistryFile) {
	t.Helper()
	reg.Revision = newHexToken16()
	data, err := json.Marshal(reg)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, f.registry, data)
	f.svc.Invalidate()
}
func (f readReviewFixture) read(t *testing.T) *RegistryFile {
	t.Helper()
	reg := ReadRegistryFile(context.Background(), f.registry, nil).File
	if reg == nil {
		t.Fatal("missing registry")
	}
	return reg
}
func (f readReviewFixture) snapshot(t *testing.T) *Library {
	t.Helper()
	s, err := f.svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	return s
}
func (f readReviewFixture) visibility(t *testing.T, listed bool, paths ...string) {
	t.Helper()
	snap := f.snapshot(t)
	ids := []string{}
	for _, p := range paths {
		ids = append(ids, PathID(p))
	}
	if _, err := f.svc.SetVisibilityBatch(context.Background(), SetVisibilityBatchRequest{Version: snap.Version, Confirmed: true, Listed: listed, FileIDs: ids}); err != nil {
		t.Fatal(err)
	}
}
func (f readReviewFixture) seedPair(t *testing.T) {
	f.store(t, &RegistryFile{People: map[string]RegistryPerson{f.person: {Primary: map[string]string{"fastq_r1": PathID(f.a1), "fastq_r2": PathID(f.a2)}}}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{}})
}

func TestReadReviewRenameKeepsUnresolvedChoice(t *testing.T) {
	f := newReadReviewFixture(t, true)
	f.catalog(t, map[string]any{"fastq_r1": f.a1})
	choice := map[string]string{"fastq_r2": PathID(f.b2)}
	f.store(t, &RegistryFile{People: map[string]RegistryPerson{f.person: {Primary: choice}}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{}})
	migrateLegacyRegistryToMyGenomes(context.Background(), f.root, f.registry, nil)
	f.svc.Invalidate()
	before := f.snapshot(t)
	if p := findPerson(before, f.person); p == nil || !p.ReadDefaultsUnresolved {
		t.Fatal("conflict was not migrated/preserved")
	}
	if _, err := f.svc.EditPerson(context.Background(), f.person, EditPersonRequest{Version: before.Version, Name: "Renamed", HasNote: true, Note: "updated"}); err != nil {
		t.Fatal(err)
	}
	if got := f.read(t).People[f.person].Primary; !reflect.DeepEqual(got, choice) {
		t.Fatalf("rename lost choice: %#v", got)
	}
	after := f.snapshot(t)
	p := findPerson(after, f.person)
	if p == nil || p.Name != "Renamed" || !p.ReadDefaultsUnresolved {
		t.Fatalf("rename lost diagnostic: %#v", p)
	}
}

func TestReadReviewRestoreRespectsCatalogue(t *testing.T) {
	f := newReadReviewFixture(t, true)
	f.catalog(t, map[string]any{"fastq_r2": f.b2})
	f.store(t, &RegistryFile{People: map[string]RegistryPerson{}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{PathID(f.a1): {Location: f.a1, Hidden: true, Primary: &RemovedPrimaryRecord{PersonID: f.person, Slots: []string{"fastq_r1"}, Mate: map[string]string{"fastq_r2": PathID(f.a2)}}}}})
	f.visibility(t, true, f.a1)
	p := findPerson(f.snapshot(t), f.person)
	if p == nil || !p.ReadDefaultsUnresolved {
		t.Fatal("conflicting catalogue ignored during restore")
	}
	data, err := os.ReadFile(filepath.Join(f.folder, GenomeConfigFileName))
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := toml.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	if _, exists := doc["fastq_r1"]; exists {
		t.Fatal("restored conflicting R1 into catalogue")
	}
}

func TestReadReviewRestoreOrderAndRehide(t *testing.T) {
	for _, batch := range []bool{false, true} {
		for _, rehide := range []bool{false, true} {
			name := "sequential"
			if batch {
				name = "batch"
			}
			if rehide {
				name += "-rehide"
			}
			t.Run(name, func(t *testing.T) {
				f := newReadReviewFixture(t, false)
				f.seedPair(t)
				if batch {
					f.visibility(t, false, f.a1, f.a2)
				} else {
					f.visibility(t, false, f.a1)
					f.visibility(t, false, f.a2)
				}
				f.visibility(t, true, f.a1)
				if rehide {
					f.visibility(t, false, f.a1)
					held := f.read(t).Visibility[PathID(f.a1)].Primary
					if held == nil || held.Mate["fastq_r2"] != PathID(f.a2) {
						t.Fatal("hiding pending R1 lost its held mate")
					}
					f.visibility(t, true, f.a1)
				}
				f.visibility(t, true, f.a2)
				got := f.read(t).People[f.person].Primary
				if got["fastq_r1"] != PathID(f.a1) || got["fastq_r2"] != PathID(f.a2) {
					t.Fatalf("restored pair split: %#v", got)
				}
				if p := findPerson(f.snapshot(t), f.person); p == nil || p.ReadDefaultsUnresolved {
					t.Fatal("pending diagnostic survived complete restoration")
				}
			})
		}
	}
}

func TestReadReviewLegacyIDIsRekeyedAndCleared(t *testing.T) {
	f := newReadReviewFixture(t, true)
	legacy := newHexToken16()
	f.store(t, &RegistryFile{People: map[string]RegistryPerson{legacy: {Name: "Imported", Created: true, Primary: map[string]string{"fastq_r1": PathID(f.a1), "fastq_r2": PathID(filepath.Join(f.folder, "missing.fq"))}}}, Assignments: map[string]RegistryAssignment{PathID(f.a1): {Person: legacy, Name: "Imported", Location: f.a1}}, Visibility: map[string]RegistryVisEntry{}})
	migrateLegacyRegistryToMyGenomes(context.Background(), f.root, f.registry, nil)
	f.svc.Invalidate()
	snap := f.snapshot(t)
	folder := filepath.Join(f.root, "Imported")
	id := PathID(folder)
	reg := f.read(t)
	if len(reg.People[legacy].Primary) > 0 || len(reg.People[id].Primary) != 2 {
		t.Fatalf("unresolved choice kept under legacy ID: %#v", reg.People)
	}
	if p := findPerson(snap, id); p == nil || !p.ReadDefaultsUnresolved {
		t.Fatal("rekeyed choice has no entry diagnostic")
	}
	if _, err := f.svc.SetPrimary(context.Background(), id, SetPrimaryRequest{Version: snap.Version, FileID: PathID(f.a1)}); err != nil {
		t.Fatal(err)
	}
	if len(f.read(t).People[id].Primary) > 0 || len(f.read(t).People[legacy].Primary) > 0 {
		t.Fatal("explicit choice did not clear old override")
	}
}

func TestReadReviewRegisterBeyondLimitGetsDefault(t *testing.T) {
	base := realTempDir(t)
	root := filepath.Join(base, "people")
	writeFile(t, filepath.Join(root, "a.fq"), []byte("@r\nA\n+\nI\n"))
	selected := filepath.Join(root, "z_R1.fq")
	writeFile(t, selected, []byte("@r\nA\n+\nI\n"))
	svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: filepath.Join(base, "state", "library.json"), MaxFiles: 1})
	defer svc.Close()
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if !snap.Truncated {
		t.Fatal("fixture did not truncate")
	}
	selection, err := svc.ResolveGenomeSelection(context.Background(), PathID(root), "z_R1.fq")
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.Register(context.Background(), RegisterRequest{Version: snap.Version, Name: "Registered", Root: PathID(root), Path: "z_R1.fq", FileVersion: selection.FileVersion})
	if err != nil {
		t.Fatal(err)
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
	value, _ := doc["fastq_r1"].(string)
	if value == "" || PathKey(resolveCatalogPath(folder, value)) != PathKey(selected) {
		t.Fatalf("registered file has no default: %s", data)
	}
}

func TestReadReviewRehidePendingCatalogueChoice(t *testing.T) {
	f := newReadReviewFixture(t, true)
	f.catalog(t, map[string]any{"fastq_r2": f.b2})
	f.store(t, &RegistryFile{People: map[string]RegistryPerson{}, Assignments: map[string]RegistryAssignment{}, Visibility: map[string]RegistryVisEntry{PathID(f.a1): {Location: f.a1, Hidden: true, Primary: &RemovedPrimaryRecord{PersonID: f.person, Slots: []string{"fastq_r1"}, Mate: map[string]string{"fastq_r2": PathID(f.a2)}}}}})
	f.visibility(t, true, f.a1)
	f.visibility(t, false, f.a1)
	held := f.read(t).Visibility[PathID(f.a1)].Primary
	if held == nil || held.Mate["fastq_r2"] != PathID(f.a2) {
		t.Fatal("catalogue-authoritative hide lost pending choice")
	}
	f.visibility(t, true, f.a1)
	if p := findPerson(f.snapshot(t), f.person); p == nil || !p.ReadDefaultsUnresolved {
		t.Fatal("rehide/restore lost conflict diagnostic")
	}
}
