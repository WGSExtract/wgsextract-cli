package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func newBundleAssetTestServer(t *testing.T, cfg Config) *Server {
	t.Helper()
	if cfg.APIToken == "" {
		cfg.APIToken = "test-desktop-token"
	}
	if cfg.ListenPort == 0 {
		cfg.ListenPort = 48201
	}
	srv, err := New(cfg)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	return srv
}

func desktopAssetRequest(method, target string, port int, token string) *http.Request {
	req := httptest.NewRequest(method, "http://127.0.0.1:48201"+target, nil)
	req.Host = "127.0.0.1:48201"
	req.RemoteAddr = "127.0.0.1:54321"
	if token != "" {
		req.Header.Set("X-GFC-Token", token)
	}
	return req
}

func TestBundleFileAndFaviconServingAndConfinement(t *testing.T) {
	bundleDir := t.TempDir()
	outsideDir := t.TempDir()
	assetsDir := filepath.Join(bundleDir, "Assets")
	if err := os.MkdirAll(assetsDir, 0o755); err != nil {
		t.Fatalf("mkdir Assets: %v", err)
	}
	iconBytes := []byte("\x89PNG\r\n\x1a\nfake-png-icon")
	faviconBytes := []byte{0x00, 0x00, 0x01, 0x00, 0x01, 0x00}
	if err := os.WriteFile(filepath.Join(assetsDir, "icon.png"), iconBytes, 0o644); err != nil {
		t.Fatalf("write icon.png: %v", err)
	}
	if err := os.WriteFile(filepath.Join(assetsDir, "favicon.ico"), faviconBytes, 0o644); err != nil {
		t.Fatalf("write favicon.ico: %v", err)
	}
	if err := os.WriteFile(filepath.Join(outsideDir, "secret.txt"), []byte("top-secret"), 0o600); err != nil {
		t.Fatalf("write outside secret: %v", err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot: bundleDir,
		ListenPort: 48201,
	})
	handler := srv.Handler()

	// 1. GET /bundle-file?path=Assets/icon.png -> 200 image/png with exact bytes.
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/bundle-file?path=Assets/icon.png", 48201, ""))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /bundle-file icon status = %d, want 200 (body=%q)", rec.Code, rec.Body.String())
	}
	if got := rec.Header().Get("Content-Type"); got != "image/png" {
		t.Fatalf("GET /bundle-file icon Content-Type = %q, want image/png", got)
	}
	if !bytes.Equal(rec.Body.Bytes(), iconBytes) {
		t.Fatalf("GET /bundle-file icon body mismatch")
	}

	// 2. HEAD /bundle-file?path=Assets/icon.png -> 200 image/png with empty body and Content-Length.
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodHead, "/bundle-file?path=Assets/icon.png", 48201, ""))
	if rec.Code != http.StatusOK || rec.Body.Len() != 0 {
		t.Fatalf("HEAD /bundle-file icon status=%d bodyLen=%d", rec.Code, rec.Body.Len())
	}
	if rec.Header().Get("Content-Length") == "" {
		t.Fatalf("HEAD /bundle-file missing Content-Length")
	}

	// 3. GET & HEAD /favicon.ico -> 200 image/x-icon.
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/favicon.ico", 48201, ""))
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "image/x-icon" || !bytes.Equal(rec.Body.Bytes(), faviconBytes) {
		t.Fatalf("GET /favicon.ico status=%d ct=%q len=%d", rec.Code, rec.Header().Get("Content-Type"), rec.Body.Len())
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodHead, "/favicon.ico", 48201, ""))
	if rec.Code != http.StatusOK || rec.Body.Len() != 0 {
		t.Fatalf("HEAD /favicon.ico status=%d bodyLen=%d", rec.Code, rec.Body.Len())
	}

	// 4. Traversal, absolute paths, backslashes, directories, empty paths -> 404.
	badPaths := []string{
		"/bundle-file",
		"/bundle-file?path=",
		"/bundle-file?path=../secret.txt",
		"/bundle-file?path=Assets/../secret.txt",
		"/bundle-file?path=/etc/passwd",
		"/bundle-file?path=Assets%5Cicon.png",
		"/bundle-file?path=C:icon.png",
		"/bundle-file?path=Assets",
		"/bundle-file?path=Assets/missing.png",
	}
	for _, target := range badPaths {
		rec = httptest.NewRecorder()
		handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, target, 48201, ""))
		if rec.Code != http.StatusNotFound {
			t.Fatalf("GET %s status = %d, want 404 (body=%q)", target, rec.Code, rec.Body.String())
		}
	}

	// 5. Symlinks (both escaping outside root and pointing inside root) must be refused (no-follow).
	if runtime.GOOS != "windows" {
		escapeLink := filepath.Join(assetsDir, "escape.png")
		if err := os.Symlink(filepath.Join(outsideDir, "secret.txt"), escapeLink); err != nil {
			t.Fatalf("symlink escape: %v", err)
		}
		insideLink := filepath.Join(assetsDir, "alias.png")
		if err := os.Symlink(filepath.Join(assetsDir, "icon.png"), insideLink); err != nil {
			t.Fatalf("symlink inside: %v", err)
		}
		for _, target := range []string{"/bundle-file?path=Assets/escape.png", "/bundle-file?path=Assets/alias.png"} {
			rec = httptest.NewRecorder()
			handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, target, 48201, ""))
			if rec.Code != http.StatusNotFound {
				t.Fatalf("GET symlink %s status = %d, want 404", target, rec.Code)
			}
		}
	}

	// 6. Fallback order for /favicon.ico: Assets/favicon.ico -> favicon.ico -> Assets/icon.png.
	if err := os.Remove(filepath.Join(assetsDir, "favicon.ico")); err != nil {
		t.Fatalf("remove Assets/favicon.ico: %v", err)
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/favicon.ico", 48201, ""))
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "image/png" || !bytes.Equal(rec.Body.Bytes(), iconBytes) {
		t.Fatalf("fallback /favicon.ico -> Assets/icon.png got status=%d ct=%q", rec.Code, rec.Header().Get("Content-Type"))
	}

	// 7. Non-desktop access control: /bundle-file is desktop-only (403); /favicon.ico respects remote access setting.
	nonDesktopReq := func(target string) *http.Request {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:48201"+target, nil)
		req.Host = "127.0.0.1:48201"
		req.RemoteAddr = "192.168.1.50:54321"
		return req
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, nonDesktopReq("/bundle-file?path=Assets/icon.png"))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("non-desktop /bundle-file status = %d, want 403", rec.Code)
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, nonDesktopReq("/favicon.ico"))
	if rec.Code != http.StatusForbidden {
		t.Fatalf("non-desktop /favicon.ico (remote disabled) status = %d, want 403", rec.Code)
	}

	remoteSrv := newBundleAssetTestServer(t, Config{
		BundleRoot:         bundleDir,
		ListenPort:         48201,
		RemotePasswordHash: "scrypt$dummy$hash",
	})
	rec = httptest.NewRecorder()
	remoteSrv.Handler().ServeHTTP(rec, nonDesktopReq("/favicon.ico"))
	if rec.Code != http.StatusOK {
		t.Fatalf("non-desktop /favicon.ico (remote enabled) status = %d, want 200", rec.Code)
	}
}

func TestBundleFileRefusesOnlineOnlyAsset(t *testing.T) {
	bundleDir := t.TempDir()
	assetsDir := filepath.Join(bundleDir, "Assets")
	if err := os.MkdirAll(assetsDir, 0o755); err != nil {
		t.Fatalf("mkdir Assets: %v", err)
	}
	if err := os.WriteFile(filepath.Join(assetsDir, "icon.png"), []byte("placeholder"), 0o644); err != nil {
		t.Fatalf("write icon.png: %v", err)
	}
	srv := newBundleAssetTestServer(t, Config{
		BundleRoot: bundleDir,
		ListenPort: 48201,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return strings.HasSuffix(p, "icon.png"), nil
		},
	})
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/bundle-file?path=Assets/icon.png", 48201, ""))
	if rec.Code != http.StatusConflict {
		t.Fatalf("online-only /bundle-file status = %d, want 409", rec.Code)
	}
}

func writeTestWGSExtractBundle(t *testing.T, bundleDir string, runScriptBody string) {
	t.Helper()
	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatalf("mkdir scripts: %v", err)
	}
	manifestJSON := `{
  "id": "wgs-extract",
  "displayName": "WGS Extract",
  "summary": "Summary",
  "setup": {
    "steps": [
      {
        "id": "install-wgsextract",
        "kind": "setupScript",
        "label": "Install CLI",
        "value": "scripts/run-wgsextract.sh"
      }
    ]
  },
  "pages": [
    {
      "id": "tools",
      "title": "Tools",
      "sections": [
        {
          "id": "tool-management",
          "title": "Tools",
          "controls": [
            {
              "id": "tools",
              "kind": "libraryList",
              "label": "Tools",
              "dataSource": {
                "path": "scripts/run-wgsextract.sh",
                "arguments": ["--json", "deps", "list"]
              }
            }
          ]
        }
      ]
    }
  ]
}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o644); err != nil {
		t.Fatalf("write manifest.json: %v", err)
	}
	if runScriptBody != "" {
		scriptName := "run-wgsextract.sh"
		if runtime.GOOS == "windows" {
			scriptName = "run-wgsextract.ps1"
		}
		scriptPath := filepath.Join(scriptsDir, scriptName)
		if err := os.WriteFile(scriptPath, []byte(runScriptBody), 0o755); err != nil {
			t.Fatalf("write %s: %v", scriptName, err)
		}
	}
}

type manifestSetupProbeResponse struct {
	BundleState struct {
		SetupRun *struct {
			Status string `json:"status"`
		} `json:"setupRun"`
	} `json:"bundleState"`
}

type nextSetupProbeResponse struct {
	LastRun string `json:"lastRun"`
}

type dataSourceProbeRequest struct {
	Source struct {
		PageID    string `json:"pageID"`
		SectionID string `json:"sectionID"`
		ControlID string `json:"controlID"`
	} `json:"source"`
}

type dataSourceRowsResponse struct {
	AppDir string `json:"appDir"`
	Source string `json:"source"`
}

func TestManifestAndDataSourceRecognizeConfiguredPythonPixiRuntime(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	pixiRoot := t.TempDir()
	var pyPath string
	if runtime.GOOS == "windows" {
		pyDir := filepath.Join(pixiRoot, ".pixi", "envs", "default")
		if err := os.MkdirAll(filepath.Join(pyDir, "conda-meta"), 0o755); err != nil {
			t.Fatalf("mkdir conda-meta: %v", err)
		}
		pyPath = filepath.Join(pyDir, "python.exe")
	} else {
		pyDir := filepath.Join(pixiRoot, ".pixi", "envs", "default", "bin")
		if err := os.MkdirAll(pyDir, 0o755); err != nil {
			t.Fatalf("mkdir bin: %v", err)
		}
		if err := os.MkdirAll(filepath.Join(pixiRoot, ".pixi", "envs", "default", "conda-meta"), 0o755); err != nil {
			t.Fatalf("mkdir conda-meta: %v", err)
		}
		pyPath = filepath.Join(pyDir, "python")
	}
	if err := os.WriteFile(pyPath, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}
	if err := os.WriteFile(filepath.Join(pixiRoot, ".pixi", "envs", "default", "conda-meta", "pixi"), []byte("{}"), 0o644); err != nil {
		t.Fatalf("write conda-meta/pixi: %v", err)
	}

	scriptBody := "#!/bin/sh\nprintf '{\"appDir\":\"%s\",\"source\":\"wrapper\"}\\n' \"${WGSEXTRACT_APP_DIR:-}\"\n"
	if runtime.GOOS == "windows" {
		scriptBody = "$d = ($env:WGSEXTRACT_APP_DIR -replace '\\\\', '\\\\\\\\')\nWrite-Output (\"{\"\"appDir\"\":\"\"$d\"\",\"\"source\"\":\"\"wrapper\"\"}\")\n"
	}
	writeTestWGSExtractBundle(t, bundleDir, scriptBody)

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       bundleDir,
		WorkspaceDir:     wsDir,
		PythonExecutable: pyPath,
		ListenPort:       48201,
		APIToken:         "tok-setup-1",
	})
	handler := srv.Handler()

	// 1. GET /api/manifest infers setupRun.status == "ok" when --python points to a working Pixi runtime.
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-setup-1"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var manifestResp manifestSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &manifestResp); err != nil {
		t.Fatalf("decode manifest: %v", err)
	}
	if manifestResp.BundleState.SetupRun == nil || manifestResp.BundleState.SetupRun.Status != "ok" {
		t.Fatalf("expected inferred setupRun.status=ok, got %+v", manifestResp.BundleState.SetupRun)
	}

	// 2. POST /api/next/setup also reports lastRun == "ok".
	nsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader("{}"))
	nsReq.Host = "127.0.0.1:48201"
	nsReq.RemoteAddr = "127.0.0.1:54321"
	nsReq.Header.Set("X-GFC-Token", "tok-setup-1")
	nsReq.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, nsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/next/setup status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var nextSetup nextSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &nextSetup); err != nil {
		t.Fatalf("decode /api/next/setup: %v", err)
	}
	if nextSetup.LastRun != "ok" {
		t.Fatalf("POST /api/next/setup lastRun = %q, want ok", nextSetup.LastRun)
	}

	// 3. POST /api/datasource injects WGSEXTRACT_APP_DIR from the Pixi --python runtime.
	var dsPayload dataSourceProbeRequest
	dsPayload.Source.PageID = "tools"
	dsPayload.Source.SectionID = "tool-management"
	dsPayload.Source.ControlID = "tools"
	rawDS, _ := json.Marshal(dsPayload)
	dsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/datasource", bytes.NewReader(rawDS))
	dsReq.Host = "127.0.0.1:48201"
	dsReq.RemoteAddr = "127.0.0.1:54321"
	dsReq.Header.Set("X-GFC-Token", "tok-setup-1")
	dsReq.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, dsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/datasource status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var dsOut dataSourceRowsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &dsOut); err != nil {
		t.Fatalf("decode datasource: %v", err)
	}
	if filepath.Clean(dsOut.AppDir) != filepath.Clean(pixiRoot) {
		t.Fatalf("WGSEXTRACT_APP_DIR = %q, want %q", dsOut.AppDir, pixiRoot)
	}
}

func TestManifestLeavesSetupNilWithoutWorkingRuntime(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	writeTestWGSExtractBundle(t, bundleDir, "")

	for _, tc := range []struct {
		name   string
		pyExec string
	}{
		{name: "no python configured", pyExec: ""},
		{name: "missing python path", pyExec: filepath.Join(t.TempDir(), "does-not-exist-python")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := newBundleAssetTestServer(t, Config{
				BundleRoot:       bundleDir,
				WorkspaceDir:     wsDir,
				AppSupportDir:    t.TempDir(),
				PythonExecutable: tc.pyExec,
				ListenPort:       48201,
				APIToken:         "tok-setup-nil",
			})
			rec := httptest.NewRecorder()
			srv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-setup-nil"))
			if rec.Code != http.StatusOK {
				t.Fatalf("GET /api/manifest status = %d, body=%s", rec.Code, rec.Body.String())
			}
			var resp manifestSetupProbeResponse
			if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
				t.Fatalf("decode manifest: %v", err)
			}
			if resp.BundleState.SetupRun != nil {
				t.Fatalf("expected nil setupRun when no runtime is installed, got %+v", resp.BundleState.SetupRun)
			}
		})
	}
}

func TestDataSourceFallsBackToConfiguredNonPixiPythonOnSetupRequired(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub test")
	}
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	venvBin := filepath.Join(t.TempDir(), "bin")
	if err := os.MkdirAll(venvBin, 0o755); err != nil {
		t.Fatalf("mkdir venv bin: %v", err)
	}
	fakePy := filepath.Join(venvBin, "python")
	fakePyBody := "#!/bin/sh\nprintf '{\"source\":\"python-fallback\"}\\n'\n"
	if err := os.WriteFile(fakePy, []byte(fakePyBody), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}
	if err := os.WriteFile(filepath.Join(venvBin, "wgsextract"), []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatalf("write sibling wgsextract: %v", err)
	}

	wrapperBody := "#!/bin/sh\nprintf 'Error: WGS Extract bundle runtime is not installed at /missing/app.\\nRun the WGS Extract setup action before running commands.\\n' >&2\nexit 127\n"
	writeTestWGSExtractBundle(t, bundleDir, wrapperBody)

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       bundleDir,
		WorkspaceDir:     wsDir,
		PythonExecutable: fakePy,
		ListenPort:       48201,
		APIToken:         "tok-fallback",
	})

	var dsPayload dataSourceProbeRequest
	dsPayload.Source.PageID = "tools"
	dsPayload.Source.SectionID = "tool-management"
	dsPayload.Source.ControlID = "tools"
	rawDS, _ := json.Marshal(dsPayload)
	dsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/datasource", bytes.NewReader(rawDS))
	dsReq.Host = "127.0.0.1:48201"
	dsReq.RemoteAddr = "127.0.0.1:54321"
	dsReq.Header.Set("X-GFC-Token", "tok-fallback")
	dsReq.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, dsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/datasource fallback status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var out dataSourceRowsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("decode fallback datasource: %v", err)
	}
	if out.Source != "python-fallback" {
		t.Fatalf("datasource source = %q, want python-fallback", out.Source)
	}
}
