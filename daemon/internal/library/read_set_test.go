package library

import (
	"encoding/json"
	"os"
	"path"
	"path/filepath"
	"reflect"
	"slices"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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

type readFilenameSet struct {
	Name   string
	Files  []string
	Status string
	Pairs  [][2]int
	Anchor *int
}

func readFilenameSets(t *testing.T) []readFilenameSet {
	t.Helper()
	data, err := os.ReadFile("../../../tests/fixtures/read_set/name_sets.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []readFilenameSet
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	return cases
}

func TestReadFilenameSetsSharedContract(t *testing.T) {
	for _, tc := range readFilenameSets(t) {
		t.Run(tc.Name, func(t *testing.T) {
			var files []*readCandidate
			for _, name := range tc.Files {
				files = append(files, readCandidateFromMeta(filepath.FromSlash(name), OriginLab, confined.FileMeta{IsRegular: true}))
			}
			inventory := slices.Clone(files)
			for range 2 {
				result := resolveReadSet(readRequest{Candidates: inventory})
				if result.Status != tc.Status || (tc.Status == "ambiguous" && result.Selected != nil) {
					t.Fatalf("got %#v; want %s", result, tc.Status)
				}
				var pairs [][2]int
				for _, c := range choicesOfReadResolution(result) {
					if c.R1 != nil && c.R2 != nil {
						pairs = append(pairs, [2]int{slices.Index(files, c.R1), slices.Index(files, c.R2)})
					}
				}
				if !slices.Equal(pairs, tc.Pairs) {
					t.Fatalf("pairs %v, want %v", pairs, tc.Pairs)
				}
				anchored := resolveReadSet(readRequest{Candidates: inventory, Saved: &readChoice{R1: files[0], Origin: "saved_legacy"}})
				var mate *readCandidate
				if tc.Anchor != nil {
					mate = files[*tc.Anchor]
				}
				if anchored.Selected == nil || anchored.Selected.R1 != files[0] || anchored.Selected.R2 != mate || (mate == nil && anchored.Status != "single_end") {
					t.Fatalf("wrong anchored choice: %#v", anchored)
				}
				slices.Reverse(inventory)
			}
		})
	}
}

func TestNumericRepeatDoesNotChangeReadChoices(t *testing.T) {
	meta := confined.FileMeta{IsRegular: true}
	first := readCandidateFromMeta("sample_1_val_1.fq", OriginLab, meta)
	second := readCandidateFromMeta("sample_2_val_2.fq", OriginLab, meta)
	for _, origin := range []string{"saved_legacy", "explicit_run"} {
		for _, tc := range []struct {
			first, second *readCandidate
			status        string
		}{
			{first, nil, "single_end"}, {nil, second, "missing_mate"}, {first, second, "complete_pair"},
		} {
			choice := &readChoice{tc.first, tc.second, origin}
			req := readRequest{Candidates: []*readCandidate{first, second}}
			if origin == "saved_legacy" {
				req.Saved = choice
			} else {
				req.Explicit = choice
			}
			result := resolveReadSet(req)
			if result.Status != tc.status || !reflect.DeepEqual(result.Selected, choice) || (tc.status == "complete_pair" && !slices.Contains(result.Warnings, "names_unverified")) {
				t.Errorf("changed %s choice %s: %#v", origin, tc.status, result)
			}
		}
	}
}
