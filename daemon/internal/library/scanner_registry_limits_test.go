package library

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestRegistryExtrasRespectScanLimits(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, ".hidden", "extra.vcf")
	writeFile(t, path, []byte("##fileformat=VCFv4.2\n"))
	dir, err := os.Open(filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	fp, _, err := ComputeBrowseFingerprint(dir, filepath.Base(path))
	_ = dir.Close()
	if err != nil {
		t.Fatal(err)
	}
	id := PathID(path)
	roots := []string{root}
	opts := Options{AllowedRoots: roots, MaxEntries: 1, MaxFiles: 1}
	svc := NewService(opts)
	for name, reg := range map[string]*RegistryFile{
		"visibility": {Visibility: map[string]RegistryVisEntry{id: {Location: path}}},
		"assignment": {Assignments: map[string]RegistryAssignment{id: {Location: path, Person: PathID(root), Name: "Alice", Fingerprint: fp}}},
	} {
		t.Run(name, func(t *testing.T) {
			for _, budget := range [][2]int{{0, 0}, {0, 1}, {1, 0}} {
				entries, files := budget[0], budget[1]
				full := entries == opts.MaxEntries || files == opts.MaxFiles
				truncated := false
				probe := func(context.Context, string) (bool, error) {
					if full {
						t.Error("verified an extra after exhausting the scan budget")
					}
					return false, nil
				}
				a, v, _, err := svc.resolveRegistryExtras(context.Background(), roots, roots, opts, &entries, &files, &truncated, reg, nil, true, probe)
				if err != nil {
					t.Fatal(err)
				}
				if full {
					if !truncated || len(a)+len(v) != 0 || entries != budget[0] || files != budget[1] {
						t.Errorf("budget %v: got %d extras, truncated=%v, counts=%d/%d", budget, len(a)+len(v), truncated, entries, files)
					}
				} else if truncated || len(a)+len(v) != 1 || entries != 1 || files != 1 {
					t.Errorf("exact fit: got %d extras, truncated=%v, counts=%d/%d", len(a)+len(v), truncated, entries, files)
				}
			}
		})
	}
}
