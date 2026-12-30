package library

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"
)

func TestFastqCompanionSharedNames(t *testing.T) {
	data, err := os.ReadFile("../../../tests/fixtures/read_set/names.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct{ Path, Role, Family, Extension string }
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, a := range cases {
		if a.Role != "r1" && a.Role != "r2" {
			continue
		}
		t.Run(a.Path, func(t *testing.T) {
			got, ok := fastqMateCandidate(strings.ToLower(a.Path))
			role, family, ext := readNameParts(got)
			if !ok || role == a.Role || family != a.Family || ext != a.Extension {
				t.Errorf("mate %q (%v): %s %s %s, source %#v", got, ok, role, family, ext, a)
			}
		})
		for _, b := range cases {
			if b.Role != "r2" {
				continue
			}
			for _, mode := range []string{"same", "different-folder", "duplicate"} {
				if mode != "same" && (a.Role != "r1" || a.Family != b.Family || a.Extension != b.Extension) {
					continue
				}
				t.Run(a.Path+"/"+b.Path+"/"+mode, func(t *testing.T) {
					files := []LibraryFile{{ID: "a", Name: a.Path, Kind: KindFASTQ}, {ID: "b", Name: b.Path, Kind: KindFASTQ}}
					locations := map[string]string{"a": filepath.Join("input", a.Path), "b": filepath.Join("input", b.Path)}
					if mode == "different-folder" {
						locations["b"] = filepath.Join("other", b.Path)
					}
					if mode == "duplicate" {
						files = append(files, LibraryFile{ID: "duplicate", Name: a.Path, Kind: KindFASTQ})
						locations["duplicate"] = locations["a"]
					}
					relateFASTQCompanions(files, locations)
					var want []string
					if mode == "same" && a.Role == "r1" && a.Family == b.Family && a.Extension == b.Extension {
						want = []string{"b"}
					}
					if !reflect.DeepEqual(files[0].CompanionIDs, want) {
						t.Errorf("companions %v; want %v", files[0].CompanionIDs, want)
					}
				})
			}
		}
	}
	var sets []struct {
		Name  string
		Files []string
	}
	data, err = os.ReadFile("../../../tests/fixtures/read_set/name_sets.json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(data, &sets); err != nil {
		t.Fatal(err)
	}
	for _, set := range sets {
		t.Run(set.Name, func(t *testing.T) {
			var files []LibraryFile
			locations := map[string]string{}
			for i, name := range set.Files {
				id := strconv.Itoa(i)
				files = append(files, LibraryFile{ID: id, Name: name, Kind: KindFASTQ})
				locations[id] = filepath.Join("input", name)
			}
			relateFASTQCompanions(files, locations)
			for i, f := range files {
				var want []string
				role, family, ext := readNameParts(f.Name)
				for j, other := range files {
					r, fam, e := readNameParts(other.Name)
					if i != j && r != role && family == fam && ext == e {
						want = append(want, other.ID)
					}
				}
				if !reflect.DeepEqual(f.CompanionIDs, want) {
					t.Errorf("%s companions %v; want %v", f.Name, f.CompanionIDs, want)
				}
			}
		})
	}
}
