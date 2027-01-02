package server_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

// Classic looks settings up as "<editor ID>.<setting ID>" and shows some of them again as page fields,
// so /api/manifest must send both. Otherwise saved library folders look unset.
func TestManifestBootstrapSendsSavedSettingsToClassic(t *testing.T) {
	t.Parallel()
	bundleDir := filepath.Clean(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
	if _, err := os.Stat(filepath.Join(bundleDir, "manifest.json")); err != nil {
		t.Skipf("shipped WGSExtract bundle not present: %v", err)
	}
	wsDir := t.TempDir()
	// "ref_path" is the setting whose ID differs from its config.toml key.
	const config = `mygenomes_library = "/data/mygenomes"
reference_library = "/data/reference"
reference_genome_library = "/data/genomes"
keep_awake = true
`
	if err := os.WriteFile(filepath.Join(wsDir, "config.toml"), []byte(config), 0o600); err != nil {
		t.Fatal(err)
	}

	apiToken := strings.Repeat("m", 32)
	srv, err := server.New(server.Config{
		APIToken:            apiToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		RepoResourcesDir:    filepath.Clean(filepath.Join("..", "..", "..", "gui", "resources")),
		AppSettingsFilePath: filepath.Join(t.TempDir(), "app-settings.json"),
		AppVersion:          "0.17.2-test",
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	req, err := http.NewRequest(http.MethodGet, ts.URL+"/api/manifest", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET /api/manifest: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/manifest status=%d", resp.StatusCode)
	}
	var payload struct {
		ConfigValues map[string]any `json:"configValues"`
		FieldValues  map[string]any `json:"fieldValues"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("decode /api/manifest: %v", err)
	}

	for key, want := range map[string]any{
		"wgs_settings.mygenomes_library":        "/data/mygenomes",
		"wgs_settings.ref_path":                 "/data/reference",
		"wgs_settings.reference_genome_library": "/data/genomes",
		"wgs_settings.keep_awake":               true,
		"wgs_settings.atomic_outputs":           false,
		"wgs_settings.temp_directory":           "",
	} {
		if got, ok := payload.ConfigValues[key]; !ok || got != want {
			t.Errorf("configValues[%q] = %v (present %t), want %v", key, got, ok, want)
		}
	}
	for id, want := range map[string]any{
		"mygenomes_library":        "/data/mygenomes",
		"ref_path":                 "/data/reference",
		"reference_genome_library": "/data/genomes",
	} {
		if got := payload.FieldValues[id]; got != want {
			t.Errorf("fieldValues[%q] = %v, want %v", id, got, want)
		}
	}
}
