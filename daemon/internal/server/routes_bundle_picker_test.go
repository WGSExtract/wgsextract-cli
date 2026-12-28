package server

import (
	"encoding/json"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBundlePickerHandlersRejectArchives(t *testing.T) {
	for _, native := range []bool{false, true} {
		t.Run(map[bool]string{false: "browser", true: "native"}[native], func(t *testing.T) {
			root := t.TempDir()
			selected := filepath.Join(root, "bundle.zip")
			if err := os.WriteFile(selected, []byte("zip"), 0o600); err != nil {
				t.Fatal(err)
			}
			picker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{"path": selected, "cancelled": false})
			}))
			defer picker.Close()
			cfg := Config{APIToken: testDesktopToken, NativeLibrary: library.NewService(library.Options{AllowedRoots: []string{root}, BrowseRoots: []string{root}})}
			if native {
				cfg.NativePickerPort = testServerPort(picker)
			}
			srv, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			ts, _ := startDesktopTestServer(t, srv)
			resp, body := doJSONString(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "bundle", "manualOnly": true, "selection": selected}, map[string]string{auth.APITokenHeader: testDesktopToken})
			if resp.StatusCode != http.StatusBadRequest || !strings.Contains(body, "Extract bundle archives first.") {
				t.Fatalf("archive picker = %d %s", resp.StatusCode, body)
			}
			if srv.consumePickedBundle(selected) {
				t.Fatal("rejected archive was remembered")
			}
			selected = filepath.Join(root, "manifest.json")
			if err := os.WriteFile(selected, []byte(`{}`), 0o600); err != nil {
				t.Fatal(err)
			}
			resp, body = doJSONString(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "bundle", "manualOnly": true, "selection": selected}, map[string]string{auth.APITokenHeader: testDesktopToken})
			if resp.StatusCode != http.StatusOK || !srv.consumePickedBundle(selected) {
				t.Fatalf("manifest picker = %d %s", resp.StatusCode, body)
			}
		})
	}
}

func TestBundlePickerRejectsArchives(t *testing.T) {
	p := filepath.Join(t.TempDir(), "bundle.zip")
	if err := os.WriteFile(p, []byte("zip"), 0o600); err != nil {
		t.Fatal(err)
	}
	if isBundleFileOrDir(p) {
		t.Fatal("picker accepted archive unsupported by default loader")
	}
}
