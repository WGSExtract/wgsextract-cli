package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestViewerLibraryTracksPreservesTruncation(t *testing.T) {
	f := newViewerTestFixture(t, func(cfg *Config, fx *viewerTestFixture) {
		for _, name := range []string{"extra-a.fastq", "extra-b.fastq"} {
			if err := os.WriteFile(filepath.Join(fx.libraryDir, name), []byte("@synthetic\nACGT\n+\nIIII\n"), 0600); err != nil {
				t.Fatal(err)
			}
		}
		cfg.NativeLibrary = library.NewService(library.Options{AllowedRoots: []string{fx.libraryDir}, MaxFiles: 1})
	})
	response, raw := doJSONString(t, f.httpSrv.Client(), http.MethodPost, f.baseURL+"/api/viewer/library-tracks", map[string]any{}, map[string]string{auth.APITokenHeader: f.apiToken})
	if response.StatusCode != http.StatusOK {
		t.Fatalf("status=%d body=%s", response.StatusCode, raw)
	}
	var body struct {
		Truncated bool `json:"truncated"`
	}
	if err := json.Unmarshal([]byte(raw), &body); err != nil {
		t.Fatal(err)
	}
	if !body.Truncated {
		t.Fatalf("incomplete track inventory lost truncation: %s", raw)
	}
}
