package library

import (
	"encoding/json"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"os"
	"path"
	"reflect"
	"testing"
)

func TestReadSetSharedContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/resolution.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name            string          `json:"name"`
		Files           []readCandidate `json:"files"`
		Saved, Explicit []*string
		Excluded        []string
		Expected        struct {
			Status, Reason, Origin  string
			Selected                []*string
			Candidates, Suggestions [][]*string
			Warnings                []string
		}
	}
	if err = json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			byPath := map[string]*readCandidate{}
			var files []*readCandidate
			for _, f := range tc.Files {
				if f.Folder == "" {
					f.Folder = path.Dir(f.Path)
				}
				if f.Extension == "" {
					_, _, f.Extension = readNameParts(f.Path)
				}
				if f.Availability == "" {
					f.Availability = "available"
				}
				if f.Origin == "" {
					f.Origin = "lab"
				}
				files = append(files, &f)
				byPath[f.Path] = &f
			}
			choice := func(paths []*string, origin string) *readChoice {
				if paths == nil {
					return nil
				}
				if len(paths) != 2 {
					t.Fatal("invalid choice fixture")
				}
				c := &readChoice{Origin: origin}
				if paths[0] != nil {
					c.R1 = byPath[*paths[0]]
					if c.R1 == nil {
						t.Fatal("unknown R1 fixture path")
					}
				}
				if paths[1] != nil {
					c.R2 = byPath[*paths[1]]
					if c.R2 == nil {
						t.Fatal("unknown R2 fixture path")
					}
				}
				return c
			}
			excluded := map[string]bool{}
			for _, p := range tc.Excluded {
				excluded[p] = true
			}
			req := readRequest{Candidates: files, Saved: choice(tc.Saved, "saved_legacy"), Explicit: choice(tc.Explicit, "explicit_run"), Excluded: excluded}
			result := resolveReadSet(req)
			origin := "inferred"
			if tc.Saved != nil {
				origin = "saved_legacy"
			}
			if tc.Explicit != nil {
				origin = "explicit_run"
			}
			if tc.Expected.Origin != "" {
				origin = tc.Expected.Origin
			}
			expected := readResolution{Status: tc.Expected.Status, Reason: tc.Expected.Reason, Selected: choice(tc.Expected.Selected, origin)}
			for _, c := range tc.Expected.Candidates {
				expected.Candidates = append(expected.Candidates, choice(c, origin))
			}
			for _, c := range tc.Expected.Suggestions {
				expected.Suggestions = append(expected.Suggestions, choice(c, origin))
			}
			expected.Warnings = append(expected.Warnings, tc.Expected.Warnings...)
			if !reflect.DeepEqual(result, expected) {
				t.Errorf("resolution:\n got %#v\nwant %#v", result, expected)
			}
		})
	}
}

func TestReadNamesSharedContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/names.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct{ Path, Role, Family, Extension string }
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Path, func(t *testing.T) {
			role, family, ext := readNameParts(tc.Path)
			if role != tc.Role || family != tc.Family || ext != tc.Extension {
				t.Fatalf("got %s %s %s; want %s %s %s", role, family, ext, tc.Role, tc.Family, tc.Extension)
			}
		})
	}
}

func TestReadLegacyRankingSharedPolicy(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/ranking.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name     string
		Ranked   []string `json:"ranked_paths"`
		Status   string
		Selected []string
		Sizes    map[string]int64
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			var files []*readCandidate
			for _, p := range tc.Ranked {
				f := readCandidateFromMeta(p, OriginLab, confined.FileMeta{IsRegular: true, Size: tc.Sizes[p]})
				files = append(files, f)
			}
			result := rankedReadDefault(resolveReadSet(readRequest{Candidates: files}))
			if result.Status != tc.Status || result.Selected == nil || result.Selected.R1.Path != tc.Selected[0] || result.Selected.R2.Path != tc.Selected[1] {
				t.Fatalf("wrong legacy rank: %#v", result)
			}
		})
	}
}

func TestReadFilenameSetsSharedContract(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/name_sets.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name   string
		Files  []string
		Status string
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			var files []*readCandidate
			for _, name := range tc.Files {
				files = append(files, readCandidateFromMeta(name, OriginLab, confined.FileMeta{IsRegular: true}))
			}
			result := resolveReadSet(readRequest{Candidates: files})
			if result.Status != tc.Status {
				t.Fatalf("got %#v; want %s", result, tc.Status)
			}
			if tc.Status == "complete_pair" {
				if result.Selected.R1 != files[0] || result.Selected.R2 != files[1] {
					t.Fatalf("wrong pair: %#v", result.Selected)
				}
			} else {
				if result.Selected != nil {
					t.Fatalf("selected ambiguous set: %#v", result.Selected)
				}
				for _, choice := range result.Candidates {
					if choice.R2 != nil && (choice.R1 == nil || choice.R1.Role != "r1" || choice.R2.Role != "r2") {
						t.Fatalf("invalid pair: %#v", choice)
					}
				}
			}
			anchored := resolveReadSet(readRequest{Candidates: files, Saved: &readChoice{R1: files[0], Origin: "saved_legacy"}})
			if tc.Name == "four-chunk-set" {
				if anchored.Selected.R1 != files[0] || anchored.Selected.R2 != files[2] {
					t.Fatalf("wrong anchored pair: %#v", anchored)
				}
			} else if tc.Status == "ambiguous" {
				if anchored.Status != "single_end" || anchored.Selected.R1 != files[0] || anchored.Selected.R2 != nil {
					t.Fatalf("paired two R1 files: %#v", anchored)
				}
			}
		})
	}
}
