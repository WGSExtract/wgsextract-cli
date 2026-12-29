package server

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestGeneCatalogFollowsWorkspaceSource(t *testing.T) {
	t.Setenv("PYTHONPATH", "")
	t.Setenv("WGSEXTRACT_APP_DIR", "")
	for _, symbol := range []string{"WORKSPACEA", "WORKSPACEB"} {
		workspace := t.TempDir()
		folder := filepath.Join(workspace, "reference", "downloads")
		if err := os.MkdirAll(folder, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(folder, "genes_hg38.tsv"), []byte("symbol\tchrom\tstart\tend\n"+symbol+"\t1\t1\t2\n"), 0600); err != nil {
			t.Fatal(err)
		}
		server := &Server{workspaceDir: workspace}
		catalog := server.loadGeneSymbolCatalog(bundleSnapshot{})
		if !reflect.DeepEqual(catalog.other, []string{symbol}) {
			t.Fatalf("catalog = %v, want %s", catalog.other, symbol)
		}
	}
}
