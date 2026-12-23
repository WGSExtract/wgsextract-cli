package library

import (
	"context"
	"path/filepath"
	"testing"
)

func TestSmallerAllowedRootRevealsOmittedFilesUnlessAccessOnly(t *testing.T) {
	root := realTempDir(t)
	earlier := filepath.Join(root, "Person-00", "earlier.fastq")
	later := filepath.Join(root, "Person-99", "later.fastq")
	for _, path := range []string{earlier, later} {
		writeFile(t, path, []byte("@synthetic\nACGT\n+\nIIII\n"))
	}
	for _, tc := range []struct {
		name       string
		roots      []string
		accessOnly bool
		want       string
	}{
		{"broad", []string{root}, false, "earlier.fastq"},
		{"smaller", []string{root, filepath.Dir(later)}, false, "later.fastq"},
		{"access-only", []string{root, filepath.Dir(later)}, true, "earlier.fastq"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			svc := NewService(Options{AllowedRoots: tc.roots, MyGenomesRoot: root, AllowedRootsAccessOnly: tc.accessOnly, MaxFiles: 1})
			defer svc.Close()
			lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			files := append([]LibraryFile{}, lib.Unassigned...)
			for _, person := range lib.People {
				files = append(files, person.Files...)
			}
			if !lib.Truncated || len(files) != 1 || files[0].Name != tc.want {
				t.Fatalf("truncated=%v files=%+v want=%s", lib.Truncated, files, tc.want)
			}
		})
	}
}
