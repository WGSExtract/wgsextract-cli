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
