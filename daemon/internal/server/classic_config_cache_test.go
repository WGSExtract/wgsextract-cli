package server

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// Classic reads share the content-validated config document, but saves and external
// edits must be visible immediately through every reader.
func TestClassicConfigDocumentCache(t *testing.T) {
	dir := realServerTempDir(t)
	configPath := filepath.Join(dir, "config.toml")
	writeConfig := func(text string) {
		t.Helper()
		if err := os.WriteFile(configPath, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	writeConfig("output_directory = \"first\"\n")
	manifest := `{"bundleID":"config-cache","pages":[{"id":"settings","sections":[{"id":"settings","controls":[{"id":"wgs_settings","kind":"configEditor","configFile":{"path":"{{usersWorkspace}}/config.toml","format":"toml"},"settings":[{"id":"out_dir","key":"output_directory","kind":"path"}]}]}]}]}`
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), []byte(manifest), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: dir, WorkspaceDir: dir, ConfigFilePath: configPath, ExplicitConfigFile: true, AppSupportDir: filepath.Join(dir, "support")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	var reads atomic.Int64
	srv.onSettingsDiskRead = func(kind, _ string) {
		if kind == "config_toml" {
			reads.Add(1)
		}
	}
	ts, _ := startDesktopTestServer(t, srv)
	post := func(route string, body string, status int) []byte {
		t.Helper()
		req, err := http.NewRequest(http.MethodPost, ts.URL+route, bytes.NewBufferString(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		data, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != status {
			t.Fatalf("%s: status %d, body %s", route, resp.StatusCode, data)
		}
		return data
	}
	load := func(want string) {
		t.Helper()
		data := post("/api/config/load", `{"controlID":"wgs_settings"}`, 200)
		var result struct {
			Values   map[string]any `json:"values"`
			Path     string         `json:"path"`
			Warnings []string       `json:"warnings"`
		}
		if err := json.Unmarshal(data, &result); err != nil {
			t.Fatal(err)
		}
		if result.Values["output_directory"] != want || result.Path != configPath || len(result.Warnings) != 0 {
			t.Fatalf("unexpected config response: %s", data)
		}
	}
	load("first")
	if reads.Load() != 1 {
		t.Fatalf("initial Classic load: content reads=%d, want 1", reads.Load())
	}
	for range 5 {
		load("first")
	}
	output, _ := srv.loadConfiguredOutputDir(srv.manifest, dir)
	if output != filepath.Join(dir, "first") {
		t.Fatalf("output dir = %q", output)
	}
	if got := srv.resolveMovableFolders()["output_directory"]; got == "" {
		t.Fatal("movable folder missing")
	}
	if reads.Load() != 8 {
		t.Fatalf("content validation across eight Classic readers: reads=%d, want 8", reads.Load())
	}
	// Mutating another caller's document cannot poison Classic values.
	doc, err := srv.readCachedConfigTOMLDoc(configPath)
	if err != nil {
		t.Fatal(err)
	}
	doc["output_directory"] = "mutated"
	load("first")
	writeConfig("output_directory = \"other\"\n") // same-size in-place edit
	load("other")
	post("/api/config/save", `{"controlID":"wgs_settings","values":{"output_directory":"saved"}}`, 200)
	load("saved")
	output, _ = srv.loadConfiguredOutputDir(srv.manifest, dir)
	if output != filepath.Join(dir, "saved") {
		t.Fatalf("saved output dir = %q", output)
	}
	writeConfig("output_directory = [broken\n")
	post("/api/config/load", `{"controlID":"wgs_settings"}`, 500)
	post("/api/config/load", `{"controlID":"wgs_settings"}`, 500)
	if err := os.Remove(configPath); err != nil {
		t.Fatal(err)
	}
	load("")
	writeConfig("output_directory = \"restored\"\n")
	load("restored")
}

func TestClassicConfigSaveCoercesToggleToTOMLBool(t *testing.T) {
	dir := realServerTempDir(t)
	configPath := filepath.Join(dir, "config.toml")
	if err := os.WriteFile(configPath, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	manifest := `{"bundleID":"config-toggle","pages":[{"id":"settings","sections":[{"id":"settings","controls":[{"id":"wgs_settings","kind":"configEditor","configFile":{"path":"{{usersWorkspace}}/config.toml","format":"toml"},"settings":[{"id":"keep_awake","key":"keep_awake","kind":"toggle","value":false}]}]}]}]}`
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), []byte(manifest), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: dir, WorkspaceDir: dir, ConfigFilePath: configPath, ExplicitConfigFile: true, AppSupportDir: filepath.Join(dir, "support")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	post := func(body string, want int) {
		t.Helper()
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, desktopJSONRequest(t.Context(), http.MethodPost, "/api/config/save", []byte(body), nil))
		if rec.Code != want {
			t.Fatalf("POST /api/config/save status=%d want=%d body=%s", rec.Code, want, rec.Body.String())
		}
	}

	post(`{"controlID":"wgs_settings","values":{"keep_awake":"true"}}`, http.StatusOK)
	raw, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), "keep_awake = true") || strings.Contains(string(raw), "'true'") || strings.Contains(string(raw), `"true"`) {
		t.Fatalf("expected native TOML bool keep_awake = true, got:\n%s", string(raw))
	}

	post(`{"controlID":"wgs_settings","values":{"keep_awake":false}}`, http.StatusOK)
	raw, err = os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), "keep_awake = false") {
		t.Fatalf("expected native TOML bool keep_awake = false, got:\n%s", string(raw))
	}

	post(`{"controlID":"wgs_settings","values":{"keep_awake":"not-a-bool"}}`, http.StatusBadRequest)
}
