package library

import (
	"encoding/json"
	"testing"
)

func TestLibraryAvatarResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value LibraryAvatar
		want  string
	}{
		{
			name: "zero",
			want: `{"path":"","mtime":0,"media_type":"","etag":"","removable":false}`,
		},
		{
			name:  "full",
			value: LibraryAvatar{Path: "photo.jpg", Mtime: 4294967296, MediaType: "image/jpeg", ETag: "etag", Removable: true},
			want:  `{"path":"photo.jpg","mtime":4294967296,"media_type":"image/jpeg","etag":"etag","removable":true}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibraryRemovableOutputsResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value any
		want  string
	}{
		{
			name:  "nil indexes",
			value: LibraryRemovableFile{},
			want:  `{"id":"","name":"","path":"","size_bytes":0,"indexes":null}`,
		},
		{
			name:  "empty indexes",
			value: LibraryRemovableFile{ID: "id", Name: "a.bam", Path: "/a.bam", SizeBytes: 4294967296, Indexes: []string{}},
			want:  `{"id":"id","name":"a.bam","path":"/a.bam","size_bytes":4294967296,"indexes":[]}`,
		},
		{
			name:  "nil files",
			value: LibraryRemovableOutputs{},
			want:  `{"version":"","destructive_allowed":false,"files":null}`,
		},
		{
			name:  "empty files",
			value: LibraryRemovableOutputs{Version: "version", DestructiveAllowed: true, Files: []LibraryRemovableFile{}},
			want:  `{"version":"version","destructive_allowed":true,"files":[]}`,
		},
		{
			name:  "full",
			value: LibraryRemovableOutputs{Version: "version", DestructiveAllowed: true, Files: []LibraryRemovableFile{{ID: "id", Name: "a.bam", Path: "/a.bam", SizeBytes: 4294967296, Indexes: []string{"/a.bam.bai"}}}},
			want:  `{"version":"version","destructive_allowed":true,"files":[{"id":"id","name":"a.bam","path":"/a.bam","size_bytes":4294967296,"indexes":["/a.bam.bai"]}]}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibraryCoverageResponseJSON(t *testing.T) {
	zero := 0.0
	no := false
	sex := LibrarySex{Value: "Male", Method: "depth", Confidence: "high", Declared: true}
	for _, tc := range []struct {
		name  string
		value any
		want  string
	}{
		{
			name:  "zero sex",
			value: LibrarySex{},
			want:  `{"value":"","method":"","confidence":"","declared":false}`,
		},
		{
			name:  "full sex",
			value: sex,
			want:  `{"value":"Male","method":"depth","confidence":"high","declared":true}`,
		},
		{
			name:  "minimal chromosome",
			value: CoverageChromosome{Name: "chr1"},
			want:  `{"name":"chr1"}`,
		},
		{
			name:  "explicit zero chromosome",
			value: CoverageChromosome{Name: "chr1", Depth: &zero, BreadthPct: &zero},
			want:  `{"name":"chr1","depth":0,"breadth_pct":0}`,
		},
		{
			name:  "nil chromosomes",
			value: CoverageSummary{},
			want:  `{"job_id":"","scope":"","sampled":false,"chromosomes":null}`,
		},
		{
			name:  "empty chromosomes",
			value: CoverageSummary{Chromosomes: []CoverageChromosome{}},
			want:  `{"job_id":"","scope":"","sampled":false,"chromosomes":[]}`,
		},
		{
			name:  "explicit zero coverage",
			value: CoverageSummary{NGapsExcluded: &no, MeanDepth: &zero, MappedPct: &zero, ReadLength: &zero, Paired: &no},
			want:  `{"job_id":"","scope":"","sampled":false,"n_gaps_excluded":false,"mean_depth":0,"mapped_pct":0,"read_length":0,"paired":false,"chromosomes":null}`,
		},
		{
			name:  "full coverage",
			value: CoverageSummary{JobID: "job", Scope: "region", Region: "chr1:1-10", Sampled: true, DepthMethod: "read_counts", BreadthMethod: "exact", NGapsExcluded: &no, MeanDepth: &zero, MappedPct: &zero, ReadLength: &zero, Paired: &no, SexEvidence: &sex, Chromosomes: []CoverageChromosome{{Name: "chr1", Depth: &zero, BreadthPct: &zero}}},
			want:  `{"job_id":"job","scope":"region","region":"chr1:1-10","sampled":true,"depth_method":"read_counts","breadth_method":"exact","n_gaps_excluded":false,"mean_depth":0,"mapped_pct":0,"read_length":0,"paired":false,"sex_evidence":{"value":"Male","method":"depth","confidence":"high","declared":true},"chromosomes":[{"name":"chr1","depth":0,"breadth_pct":0}]}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibrarySelectionResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value LibrarySelection
		want  string
	}{
		{name: "zero", want: `{"root":"","path":"","file_version":""}`},
		{name: "full", value: LibrarySelection{Root: "root", Path: "sample.bam", FileVersion: "v1"}, want: `{"root":"root","path":"sample.bam","file_version":"v1"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibraryPersonResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value LibraryPerson
		want  string
	}{
		{name: "zero", want: `{"id":"","name":"","files":null}`},
		{name: "empty_files", value: LibraryPerson{Files: []LibraryFile{}}, want: `{"id":"","name":"","files":[]}`},
		{
			name: "full",
			value: LibraryPerson{
				ID: "p1", Name: "Person", Files: []LibraryFile{{ID: "f1", Name: "sample.bam", Kind: "BAM", SizeBytes: 4294967296, Status: "ready"}},
				Note: "note", Relationship: "self", FirstTested: "2026", Folder: "folder", Location: "location",
				Avatar:      &LibraryAvatar{Path: "photo.jpg", Mtime: 4294967296, MediaType: "image/jpeg", ETag: "etag", Removable: true},
				SexEvidence: &LibrarySex{Value: "XY", Method: "coverage", Confidence: "high"}, CatalogUnreadable: true,
			},
			want: `{"id":"p1","name":"Person","files":[{"id":"f1","name":"sample.bam","kind":"BAM","size_bytes":4294967296,"status":"ready"}],"note":"note","relationship":"self","first_tested":"2026","folder":"folder","location":"location","avatar":{"path":"photo.jpg","mtime":4294967296,"media_type":"image/jpeg","etag":"etag","removable":true},"sex_evidence":{"value":"XY","method":"coverage","confidence":"high","declared":false},"catalog_unreadable":true}`,
		},
		{
			name:  "non_nil_zero_objects",
			value: LibraryPerson{Avatar: &LibraryAvatar{}, SexEvidence: &LibrarySex{}},
			want:  `{"id":"","name":"","files":null,"avatar":{"path":"","mtime":0,"media_type":"","etag":"","removable":false},"sex_evidence":{"value":"","method":"","confidence":"","declared":false}}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibraryResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name  string
		value Library
		want  string
	}{
		{name: "zero", want: `{"people":null,"unassigned":null,"unlisted":null,"truncated":false,"version":""}`},
		{name: "empty_slices", value: Library{People: []LibraryPerson{}, Unassigned: []LibraryFile{}, Unlisted: []LibraryFile{}}, want: `{"people":[],"unassigned":[],"unlisted":[],"truncated":false,"version":""}`},
		{
			name:  "full",
			value: Library{People: []LibraryPerson{{ID: "p1", Name: "Person", Files: []LibraryFile{}}}, Unassigned: []LibraryFile{{ID: "f1"}}, Unlisted: []LibraryFile{{ID: "f2"}}, Truncated: true, Version: "v1"},
			want:  `{"people":[{"id":"p1","name":"Person","files":[]}],"unassigned":[{"id":"f1","name":"","kind":"","size_bytes":0,"status":""}],"unlisted":[{"id":"f2","name":"","kind":"","size_bytes":0,"status":""}],"truncated":true,"version":"v1"}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := json.Marshal(tc.value)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != tc.want {
				t.Fatalf("JSON = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestLibraryAvatarUpdateResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name   string
		avatar *LibraryAvatar
		want   string
	}{
		{name: "nil", want: `{"avatar":null}`},
		{name: "zero", avatar: &LibraryAvatar{}, want: `{"avatar":{"path":"","mtime":0,"media_type":"","etag":"","removable":false}}`},
		{name: "full", avatar: &LibraryAvatar{Path: "photo.jpg", Mtime: 4294967296, MediaType: "image/jpeg", ETag: "tag", Removable: true}, want: `{"avatar":{"path":"photo.jpg","mtime":4294967296,"media_type":"image/jpeg","etag":"tag","removable":true}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"avatar": tc.avatar}, LibraryAvatarUpdate{Avatar: tc.avatar}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}

func TestLibraryAvatarRemovalResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name    string
		avatar  *LibraryAvatar
		removed bool
		want    string
	}{
		{name: "not removed", want: `{"avatar":null,"removed":false}`},
		{name: "removed", removed: true, want: `{"avatar":null,"removed":true}`},
		{name: "fallback", removed: true, avatar: &LibraryAvatar{Path: "fallback.jpg", Mtime: 4294967296, MediaType: "image/jpeg", ETag: "tag"}, want: `{"avatar":{"path":"fallback.jpg","mtime":4294967296,"media_type":"image/jpeg","etag":"tag","removable":false},"removed":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"removed": tc.removed, "avatar": tc.avatar}, LibraryAvatarRemoval{Removed: tc.removed, Avatar: tc.avatar}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}
