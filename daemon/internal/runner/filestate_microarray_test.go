package runner

import (
	"archive/zip"
	"compress/gzip"
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeMicroarrayFixture(t *testing.T, dir, name string, extraRows []string) string {
	t.Helper()
	var lines []string
	lines = append(lines, "# rsid\tchromosome\tposition\tgenotype")
	for i := 1; i <= 12; i++ {
		lines = append(lines, "rs"+string(rune('0'+i%10))+"\t1\t"+string(rune('1'+i%9))+"000\tAA")
	}
	lines = append(lines, extraRows...)
	content := strings.Join(lines, "\n") + "\n"
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestFileStateMicroarrayMissingYAndMt(t *testing.T) {
	dir := t.TempDir()
	both := writeMicroarrayFixture(t, dir, "both.txt", []string{
		"rsY1\tY\t2655180\tG",
		"rsM1\tMT\t263\tG",
	})
	noY := writeMicroarrayFixture(t, dir, "no_y.txt", []string{
		"rsY1\tY\t2655180\t--",
		"rsM1\tMT\t263\tG",
	})
	noMt := writeMicroarrayFixture(t, dir, "no_mt.txt", []string{
		"rsY1\tY\t2655180\tG",
	})
	noEither := writeMicroarrayFixture(t, dir, "no_either.txt", nil)

	// Also test gzip and zip variants
	gzPath := filepath.Join(dir, "no_mt.txt.gz")
	gzFile, err := os.Create(gzPath)
	if err != nil {
		t.Fatal(err)
	}
	gw := gzip.NewWriter(gzFile)
	rawNoMt, _ := os.ReadFile(noMt)
	_, _ = gw.Write(rawNoMt)
	_ = gw.Close()
	_ = gzFile.Close()

	zipPath := filepath.Join(dir, "no_y.zip")
	zf, err := os.Create(zipPath)
	if err != nil {
		t.Fatal(err)
	}
	zw := zip.NewWriter(zf)
	w, _ := zw.Create("no_y.txt")
	rawNoY, _ := os.ReadFile(noY)
	_, _ = w.Write(rawNoY)
	_ = zw.Close()
	_ = zf.Close()

	vals, err := FileStateValues(context.Background(), CommandContext{
		FieldValues: map[string]any{
			"both":     both,
			"noY":      noY,
			"noMt":     noMt,
			"noEither": noEither,
			"gz":       gzPath,
			"zip":      zipPath,
		},
	}, dir, func(context.Context, string) (bool, error) { return false, nil })
	if err != nil {
		t.Fatalf("FileStateValues error: %v", err)
	}

	checks := map[string]string{
		"both.microarrayMissingY":      "false",
		"both.microarrayMissingMt":     "false",
		"noY.microarrayMissingY":       "true",
		"noY.microarrayMissingMt":      "false",
		"noMt.microarrayMissingY":      "false",
		"noMt.microarrayMissingMt":     "true",
		"noEither.microarrayMissingY":  "true",
		"noEither.microarrayMissingMt": "true",
		"gz.microarrayMissingY":        "false",
		"gz.microarrayMissingMt":       "true",
		"zip.microarrayMissingY":       "true",
		"zip.microarrayMissingMt":      "false",
	}
	for k, want := range checks {
		if got := vals[k]; got != want {
			t.Errorf("%s = %q, want %q", k, got, want)
		}
	}
}

func TestWGSExtractManifestExpandsCommonOriginsPane(t *testing.T) {
	bundleRoot := filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract")
	manifest, err := LoadManifestFromRoot(bundleRoot)
	if err != nil {
		t.Fatalf("LoadManifestFromRoot failed: %v", err)
	}
	wantSubOrder := []string{"origins-pane", "admixture-calculator", "haplogroup-analysis", "haplogroup-analysis-mt"}
	for _, pageID := range []string{"origins", "info-bam", "raw"} {
		var found *BundlePage
		for i := range manifest.Pages {
			if manifest.Pages[i].ID == pageID {
				found = &manifest.Pages[i]
				break
			}
		}
		if found == nil {
			t.Fatalf("page %q not found in manifest", pageID)
		}
		var ids []string
		for _, sec := range found.Sections {
			for _, w := range wantSubOrder {
				if sec.ID == w {
					ids = append(ids, sec.ID)
				}
			}
		}
		if strings.Join(ids, ",") != strings.Join(wantSubOrder, ",") {
			t.Errorf("page %q Origins section order = %v, want %v", pageID, ids, wantSubOrder)
		}
	}
}
