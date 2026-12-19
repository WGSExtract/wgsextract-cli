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
