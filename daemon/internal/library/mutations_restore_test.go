package library

import (
	"context"
	"path/filepath"
	"testing"
)

func TestRestoreRegistryFastqMate(t *testing.T) {
	for _, replace := range []bool{false, true} {
		t.Run(map[bool]string{false: "unchanged", true: "newDefault"}[replace], func(t *testing.T) {
			ctx := context.Background()
			svc, root, _, _ := newMutationTestFixture(t, false, false)
			folder := filepath.Join(root, "Alice")
			var ids []string
			for _, name := range []string{"a_R1.fastq", "a_R2.fastq", "b_R1.fastq", "b_R2.fastq"} {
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
			setPair := func(i int) {
				t.Helper()
				if _, err := svc.SetPrimary(ctx, PathID(folder), SetPrimaryRequest{Version: snapshot().Version, FileID: ids[i], MateFileID: ids[i+1]}); err != nil {
					t.Fatal(err)
				}
			}
			setPair(0)
			if _, err := svc.SetVisibility(ctx, ids[0], snapshot().Version, true, false); err != nil {
				t.Fatal(err)
			}
			want := ids[:2]
			if replace {
				setPair(2)
				want = ids[2:]
			}
			if _, err := svc.SetVisibility(ctx, ids[0], snapshot().Version, true, true); err != nil {
				t.Fatal(err)
			}
			p := findPersonByName(t, snapshot(), "Alice")
			if len(p.Files) != 4 {
				t.Fatalf("restored files: %v", p.Files)
			}
			for _, f := range p.Files {
				if f.Primary != (f.ID == want[0] || f.ID == want[1]) {
					t.Errorf("%s primary=%v after restore", f.Name, f.Primary)
				}
			}
		})
	}
}
