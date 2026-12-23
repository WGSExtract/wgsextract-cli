package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestNextSetupMetadataDoesNotLaunchConfiguredPython(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("uses a POSIX executable to record import probes")
	}
	bundle, support := t.TempDir(), t.TempDir()
	manifest := `{"id":"wgs-extract","displayName":"WGS Extract","pages":[{"id":"main","title":"Main","sections":[]}]}`
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), []byte(manifest), 0600); err != nil {
		t.Fatal(err)
	}
	python := filepath.Join(t.TempDir(), "python")
	marker := filepath.Join(filepath.Dir(python), "called")
	if err := os.WriteFile(python, []byte("#!/bin/sh\ntouch \"$(dirname \"$0\")/called\"\n"), 0755); err != nil {
		t.Fatal(err)
	}
	srv := newBundleAssetTestServer(t, Config{
		BundleRoot: bundle, AppSupportDir: support, PythonExecutable: python,
		ListenPort: 48201, APIToken: "tok-metadata",
	})
	request := func(body string) map[string]any {
		t.Helper()
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader(body))
		req.Host = "127.0.0.1:48201"
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set(auth.APITokenHeader, "tok-metadata")
		req.Header.Set("Content-Type", "application/json")
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("setup status: %d %s", rec.Code, rec.Body.String())
		}
		var status map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &status); err != nil {
			t.Fatal(err)
		}
		return status
	}
	status := request(`{"metadataOnly":true}`)
	if status["cliRuntimeManaged"] != false {
		t.Fatalf("chosen Python must not be managed: %v", status)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("notice must not launch Python: marker stat = %v", err)
	}
	if _, present := status["cliRuntimeReady"]; present {
		t.Fatal("metadata-only status must not guess readiness for chosen Python")
	}
	// The full Setup page may still check a chosen interpreter explicitly.
	status = request(`{}`)
	if status["cliRuntimeReady"] != true {
		t.Fatalf("full Setup check should probe chosen Python: %v", status)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("full check did not run the recording executable: %v", err)
	}
}
