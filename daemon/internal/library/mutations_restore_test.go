package library

import (
	"context"
	"path/filepath"
	"testing"
)

func TestRestoreRegistryFastqMate(t *testing.T) {
	for _, tc := range []struct {
		name          string
		hide, restore []string
		replace       string
	}{
		{"unchanged", []string{"1"}, []string{"1"}, ""},
		{"newDefault", []string{"1"}, []string{"1"}, "pair"},
		{"batch", []string{"12"}, []string{"12"}, ""},
		{"reverseBatch", []string{"21"}, []string{"21"}, ""},
		{"read1First", []string{"12"}, []string{"1", "2"}, ""},
		{"read2First", []string{"12"}, []string{"2", "1"}, ""},
		{"separate", []string{"1", "2"}, []string{"1", "2"}, ""},
		{"reverseSeparate", []string{"2", "1"}, []string{"2", "1"}, ""},
		{"differentRead1", []string{"12"}, []string{"2", "1"}, "anchor"},
		{"differentSingleRead1", []string{"12"}, []string{"2", "1"}, "single"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			svc, root, _, _ := newMutationTestFixture(t, false, false)
			folder := filepath.Join(root, "Alice")
			var ids []string
			for _, name := range []string{"a_R1.fastq", "a_R2.fastq", "b_R1.fastq", "b_R2.fastq"} {
				if tc.replace == "single" && name == "b_R2.fastq" {
					continue
				}
				path := filepath.Join(folder, name)
				writeFile(t, path, []byte("@read\nACGT\n+\n!!!!\n"))
				ids = append(ids, PathID(path))
			}
			snapshot := func() *Library {
				t.Helper()
				lib, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
				if err != nil {
					t.Fatal(err)
				}
				return lib
			}
			setPrimary := func(first, mate string) {
				t.Helper()
				if _, err := svc.SetPrimary(ctx, PathID(folder), SetPrimaryRequest{Version: snapshot().Version, FileID: first, MateFileID: mate}); err != nil {
					t.Fatal(err)
				}
			}
			visibility := func(batch string, listed bool) {
				t.Helper()
				var files []string
				for _, read := range batch {
					files = append(files, ids[read-'1'])
				}
				if _, err := svc.SetVisibilityBatch(ctx, SetVisibilityBatchRequest{Version: snapshot().Version, Confirmed: true, Listed: listed, FileIDs: files}); err != nil {
					t.Fatal(err)
				}
			}
			setPrimary(ids[0], ids[1])
			for _, batch := range tc.hide {
				visibility(batch, false)
			}
			want := map[string]bool{ids[0]: true, ids[1]: true}
			if tc.replace == "pair" {
				setPrimary(ids[2], ids[3])
				want = map[string]bool{ids[2]: true, ids[3]: true}
			} else if tc.replace == "single" || tc.replace == "anchor" {
				setPrimary(ids[2], "")
				want = map[string]bool{ids[2]: true}
				if tc.replace == "anchor" {
					want[ids[3]] = true
				}
			}
			if tc.replace != "" {
				for _, f := range findPersonByName(t, snapshot(), "Alice").Files {
					if f.Primary != want[f.ID] {
						t.Errorf("%s primary=%v before restore", f.Name, f.Primary)
					}
				}
			}
			for _, batch := range tc.restore {
				visibility(batch, true)
				for _, f := range findPersonByName(t, snapshot(), "Alice").Files {
					if f.ID == ids[1] && f.Primary && batch == "2" && tc.restore[0] == "2" {
						t.Error("read 2 restored without its default read 1")
					}
				}
			}
			p := findPersonByName(t, snapshot(), "Alice")
			if len(p.Files) != len(ids) {
				t.Fatalf("restored files: %v", p.Files)
			}
			for _, f := range p.Files {
				if f.Primary != want[f.ID] {
					t.Errorf("%s primary=%v after restore", f.Name, f.Primary)
				}
			}
		})
	}
}
