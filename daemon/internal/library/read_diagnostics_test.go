package library

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReadDiagnosticsKeepsSavedChoiceAndCountsOtherTiers(t *testing.T) {
	f := newReadReviewFixture(t, true)
	f.catalog(t, map[string]any{"fastq_r1": f.a1, "fastq_r2": f.a2})
	snap := f.snapshot(t)
	p := findPerson(snap, f.person)
	if p == nil || p.ReadDiagnostics == nil {
		t.Fatal("missing entry read explanation")
	}
	d := p.ReadDiagnostics
	if d.AlternativeSets != 1 || len(d.Selected) != 2 || PathKey(d.Selected[0]) != PathKey(f.a1) || d.Choice != "default" {
		t.Fatalf("wrong read explanation: %#v", d)
	}
	// All tiers are counted without changing the lab-first selection policy.
	a := &readCandidate{Path: "lab.fq", Role: "unlabelled", Origin: "lab", Availability: "available"}
	b := &readCandidate{Path: "generated.fq", Role: "unlabelled", Origin: "generated", Availability: "available"}
	result := resolveReadSet(readRequest{Candidates: []*readCandidate{a, b}, Saved: &readChoice{R1: a}})
	d = describeReadSelection([]*readCandidate{a, b}, result, "default")
	if d.AlternativeSets != 1 {
		t.Fatalf("generated alternative not counted: %#v", d)
	}
}

func TestReadDiagnosticsPreservesExplicitUnusualMateSlots(t *testing.T) {
	f := newReadReviewFixture(t, true)
	for _, path := range []string{f.a1, f.b2} {
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
	}
	f.catalog(t, map[string]any{"fastq_r1": f.a2, "fastq_r2": f.b1})
	p := findPerson(f.snapshot(t), f.person)
	if p == nil || p.ReadDiagnostics == nil || len(p.ReadDiagnostics.Selected) != 2 || PathKey(p.ReadDiagnostics.Selected[0]) != PathKey(f.a2) {
		t.Fatalf("display reinterpreted saved slots: %#v", p)
	}
	if p.ReadDiagnostics.AlternativeSets != 0 {
		t.Fatalf("own files counted as alternatives: %#v", p.ReadDiagnostics)
	}
}

func TestReadDiagnosticsRemoteOmitsPathsAndCounts(t *testing.T) {
	lib := &Library{People: []LibraryPerson{{ID: "person", Name: "Person", ReadDefaultsUnresolved: true, ReadDiagnostics: &LibraryReadDiagnostics{Status: "complete_pair", Selected: []string{"/private/lab/read_R1.fq"}, AlternativeSets: 2, Choice: "default", Warnings: []string{"names_unverified"}}}}}
	remote := lib.RedactForRemote()
	data, err := json.Marshal(remote)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(data), "read_diagnostics") || strings.Contains(string(data), "/private/lab") || !remote.People[0].ReadDefaultsUnresolved {
		t.Fatalf("remote diagnostic leaked or lost unresolved flag: %s", data)
	}
	summary := lib.RedactForSummary()
	data, err = json.Marshal(summary)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(data), "read_diagnostics") || strings.Contains(string(data), "/private/lab") || !summary.People[0].ReadDefaultsUnresolved {
		t.Fatalf("summary exposes diagnostic paths or loses unresolved flag: %s", data)
	}
	clone := lib.Clone()
	clone.People[0].ReadDiagnostics.Selected[0] = "changed"
	clone.People[0].ReadDiagnostics.Warnings[0] = "changed"
	if lib.People[0].ReadDiagnostics.Selected[0] != "/private/lab/read_R1.fq" || lib.People[0].ReadDiagnostics.Warnings[0] != "names_unverified" {
		t.Fatal("diagnostics aliased the cached snapshot")
	}
}

func TestReadDiagnosticsSharedCounts(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/diagnostics.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name     string
		Files    []readCandidate
		Selected []string
		Other    int
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			var files []*readCandidate
			choice := &readChoice{}
			for i := range tc.Files {
				f := &tc.Files[i]
				f.Role, f.Family, f.Extension = readNameParts(f.Path)
				f.Folder = filepath.Dir(f.Path)
				if f.Origin == "" {
					f.Origin = "lab"
				}
				if f.Availability == "" {
					f.Availability = "available"
				}
				files = append(files, f)
				if f.Path == tc.Selected[0] {
					choice.R1 = f
				}
				if len(tc.Selected) > 1 && f.Path == tc.Selected[1] {
					choice.R2 = f
				}
			}
			d := describeReadSelection(files, checkReadChoice(choice, nil), "default")
			if d.AlternativeSets != tc.Other {
				t.Fatalf("other sets: got %d want %d", d.AlternativeSets, tc.Other)
			}
		})
	}
}

func TestReadDiagnosticsLabelsUnsavedChoiceAutomatic(t *testing.T) {
	person := &LibraryPerson{ID: "person", Files: []LibraryFile{{ID: "lab", Kind: KindFASTQ, Origin: OriginLab}, {ID: "generated", Kind: KindFASTQ, Origin: OriginGenerated}}}
	locations := map[string]string{"lab": "lab.fq", "generated": "generated.fq"}
	stamps := map[string]FileStamp{"lab": {}, "generated": {}}
	applyReadDiagnostics(person, nil, nil, locations, stamps)
	d := person.ReadDiagnostics
	if d == nil || d.Choice != "automatic" || d.AlternativeSets != 1 || len(d.Selected) != 1 || d.Selected[0] != "lab.fq" {
		t.Fatalf("inferred choice not labelled automatic: %#v", d)
	}
}

func TestReadDiagnosticsSignalsAmbiguousPacBioCandidates(t *testing.T) {
	person := &LibraryPerson{ID: "person", Files: []LibraryFile{
		{ID: "ccs", Kind: KindBAM, Origin: OriginLab},
		{ID: "subreads", Kind: KindBAM, Origin: OriginLab},
		{ID: "generated", Kind: KindFASTQ, Origin: OriginGenerated},
	}}
	locations := map[string]string{"ccs": "one.ccs.bam", "subreads": "two.subreads.bam", "generated": "generated.fq"}
	stamps := map[string]FileStamp{"ccs": {}, "subreads": {}, "generated": {}}
	applyReadDiagnostics(person, nil, nil, locations, stamps)
	d := person.ReadDiagnostics
	if d == nil || d.Status != "ambiguous" || len(d.Selected) != 0 {
		t.Fatalf("expected ambiguous read sets with no selection: %#v", d)
	}
	data, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), `"pacbio_ambiguity":true`) {
		t.Fatalf("missing PacBio ambiguity signal: %s", data)
	}
}
