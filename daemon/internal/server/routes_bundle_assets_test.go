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
	"time"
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
	if err := os.WriteFile(filepath.Join(assetsDir, "other.png"), iconBytes, 0o644); err != nil {
		t.Fatalf("write other.png: %v", err)
	}
	if err := os.WriteFile(filepath.Join(assetsDir, "favicon.ico"), faviconBytes, 0o644); err != nil {
		t.Fatalf("write favicon.ico: %v", err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "state.json"), []byte(`{"secret":"private-bundle-state"}`), 0o600); err != nil {
		t.Fatalf("write state.json: %v", err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(`{"id":"wgs-extract","displayName":"WGS Extract","iconPath":"Assets/icon.png","pages":[{"id":"main","title":"Main","sections":[]}]}`), 0o644); err != nil {
		t.Fatalf("write manifest.json: %v", err)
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

	// 4. Private files inside the bundle, undeclared assets, traversal, absolute paths -> 404 (even unauthenticated).
	badPaths := []string{
		"/bundle-file",
		"/bundle-file?path=",
		"/bundle-file?path=state.json",
		"/bundle-file?path=manifest.json",
		"/bundle-file?path=Assets/other.png",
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

	// 4b. A manifest declaring a non-image file (e.g. state.json) as iconPath must still be refused.
	nonImageBundle := t.TempDir()
	if err := os.WriteFile(filepath.Join(nonImageBundle, "state.json"), []byte(`{"secret":"private"}`), 0o600); err != nil {
		t.Fatalf("write nonImage state.json: %v", err)
	}
	if err := os.WriteFile(filepath.Join(nonImageBundle, "manifest.json"), []byte(`{"id":"wgs-extract","displayName":"WGS Extract","iconPath":"state.json","pages":[{"id":"main","title":"Main","sections":[]}]}`), 0o644); err != nil {
		t.Fatalf("write nonImage manifest.json: %v", err)
	}
	nonImageSrv := newBundleAssetTestServer(t, Config{BundleRoot: nonImageBundle, ListenPort: 48201})
	rec = httptest.NewRecorder()
	nonImageSrv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/bundle-file?path=state.json", 48201, ""))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("GET non-image declared iconPath state.json status = %d, want 404", rec.Code)
	}

	// 5. Symlinks (both escaping outside root and pointing inside root) must be refused even when declared as iconPath.
	if runtime.GOOS != "windows" {
		escapeLink := filepath.Join(assetsDir, "escape.png")
		if err := os.Symlink(filepath.Join(outsideDir, "secret.txt"), escapeLink); err != nil {
			t.Fatalf("symlink escape: %v", err)
		}
		insideLink := filepath.Join(assetsDir, "alias.png")
		if err := os.Symlink(filepath.Join(assetsDir, "icon.png"), insideLink); err != nil {
			t.Fatalf("symlink inside: %v", err)
		}
		for _, linkRel := range []string{"Assets/escape.png", "Assets/alias.png"} {
			linkBundle := t.TempDir()
			if err := os.MkdirAll(filepath.Join(linkBundle, "Assets"), 0o755); err != nil {
				t.Fatalf("mkdir linkBundle Assets: %v", err)
			}
			if err := os.WriteFile(filepath.Join(linkBundle, "Assets", "real.png"), iconBytes, 0o644); err != nil {
				t.Fatalf("write real.png: %v", err)
			}
			linkTarget := filepath.Join(outsideDir, "secret.txt")
			if linkRel == "Assets/alias.png" {
				linkTarget = filepath.Join(linkBundle, "Assets", "real.png")
			}
			if err := os.Symlink(linkTarget, filepath.Join(linkBundle, filepath.FromSlash(linkRel))); err != nil {
				t.Fatalf("symlink %s: %v", linkRel, err)
			}
			if err := os.WriteFile(filepath.Join(linkBundle, "manifest.json"), []byte(`{"id":"wgs-extract","displayName":"WGS Extract","iconPath":"`+linkRel+`","pages":[{"id":"main","title":"Main","sections":[]}]}`), 0o644); err != nil {
				t.Fatalf("write linkBundle manifest: %v", err)
			}
			linkSrv := newBundleAssetTestServer(t, Config{BundleRoot: linkBundle, ListenPort: 48201})
			rec = httptest.NewRecorder()
			linkSrv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/bundle-file?path="+linkRel, 48201, ""))
			if rec.Code != http.StatusNotFound {
				t.Fatalf("GET symlink declared iconPath %s status = %d, want 404", linkRel, rec.Code)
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
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(`{"id":"wgs-extract","displayName":"WGS Extract","iconPath":"Assets/icon.png","pages":[{"id":"main","title":"Main","sections":[]}]}`), 0o644); err != nil {
		t.Fatalf("write manifest.json: %v", err)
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
                "arguments": ["--json", "tools", "list"]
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
	CLIRuntimeReady bool `json:"cliRuntimeReady"`
	BundleState     struct {
		SetupRun *struct {
			Status string `json:"status"`
		} `json:"setupRun"`
	} `json:"bundleState"`
}

type nextSetupProbeResponse struct {
	LastRun         string `json:"lastRun"`
	CLIRuntimeReady bool   `json:"cliRuntimeReady"`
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

	// 1. GET /api/manifest reports cliRuntimeReady=true WITHOUT fabricating setupRun.
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-setup-1"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var manifestResp manifestSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &manifestResp); err != nil {
		t.Fatalf("decode manifest: %v", err)
	}
	if !manifestResp.CLIRuntimeReady {
		t.Fatalf("expected cliRuntimeReady=true when --python points to working Pixi runtime")
	}
	if manifestResp.BundleState.SetupRun != nil {
		t.Fatalf("expected nil setupRun (unverified steps must not be fabricated), got %+v", manifestResp.BundleState.SetupRun)
	}

	// 2. POST /api/next/setup reports cliRuntimeReady=true WITHOUT fabricating lastRun.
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
	if !nextSetup.CLIRuntimeReady {
		t.Fatalf("POST /api/next/setup expected cliRuntimeReady=true")
	}
	if nextSetup.LastRun != "" {
		t.Fatalf("POST /api/next/setup lastRun = %q, want empty (unconfirmed)", nextSetup.LastRun)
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
			if resp.CLIRuntimeReady {
				t.Fatalf("expected cliRuntimeReady=false when no runtime is installed")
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

func TestOnlineOnlyInterpreterRefusedBeforeProbeAndFallback(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub test")
	}
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	markerFile := filepath.Join(t.TempDir(), "executed.marker")
	fakePy := filepath.Join(t.TempDir(), "python")
	fakePyBody := "#!/bin/sh\necho ran > " + markerFile + "\nprintf '{\"source\":\"should-not-run\"}\\n'\n"
	if err := os.WriteFile(fakePy, []byte(fakePyBody), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}

	wrapperBody := "#!/bin/sh\nprintf 'Error: WGS Extract bundle runtime is not installed at /missing/app.\\nRun the WGS Extract setup action before running commands.\\n' >&2\nexit 127\n"
	writeTestWGSExtractBundle(t, bundleDir, wrapperBody)

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       bundleDir,
		WorkspaceDir:     wsDir,
		PythonExecutable: fakePy,
		ListenPort:       48201,
		APIToken:         "tok-online-py",
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(fakePy), nil
		},
	})

	// 1. GET /api/manifest must NOT execute the online-only Python during import probing.
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-online-py"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status = %d, body=%s", rec.Code, rec.Body.String())
	}
	var manifestResp manifestSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &manifestResp); err != nil {
		t.Fatalf("decode manifest: %v", err)
	}
	if manifestResp.CLIRuntimeReady {
		t.Fatalf("expected cliRuntimeReady=false for online-only interpreter")
	}
	if _, err := os.Stat(markerFile); !os.IsNotExist(err) {
		t.Fatalf("online-only Python interpreter was executed during import probe!")
	}

	// 2. POST /api/datasource fallback must return 409 online_only without executing Python.
	var dsPayload dataSourceProbeRequest
	dsPayload.Source.PageID = "tools"
	dsPayload.Source.SectionID = "tool-management"
	dsPayload.Source.ControlID = "tools"
	rawDS, _ := json.Marshal(dsPayload)
	dsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/datasource", bytes.NewReader(rawDS))
	dsReq.Host = "127.0.0.1:48201"
	dsReq.RemoteAddr = "127.0.0.1:54321"
	dsReq.Header.Set("X-GFC-Token", "tok-online-py")
	dsReq.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, dsReq)
	if rec.Code != http.StatusConflict {
		t.Fatalf("POST /api/datasource with online-only interpreter status = %d, want 409 (body=%s)", rec.Code, rec.Body.String())
	}
	if _, err := os.Stat(markerFile); !os.IsNotExist(err) {
		t.Fatalf("online-only Python interpreter was executed during datasource fallback!")
	}
}

func TestOnlineOnlyConfigPathRefusedInConfiguredPythonFallback(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub test")
	}
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	configPath := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(configPath, []byte("# placeholder\n"), 0o600); err != nil {
		t.Fatalf("write config.toml: %v", err)
	}
	t.Setenv("WGSEXTRACT_GUI_CONFIG_PATH", configPath)

	markerFile := filepath.Join(t.TempDir(), "executed.marker")
	venvBin := filepath.Join(t.TempDir(), "bin")
	if err := os.MkdirAll(venvBin, 0o755); err != nil {
		t.Fatalf("mkdir venv bin: %v", err)
	}
	fakePy := filepath.Join(venvBin, "python")
	fakePyBody := "#!/bin/sh\necho ran > " + markerFile + "\nprintf '{\"source\":\"should-not-run\"}\\n'\n"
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
		APIToken:         "tok-online-cfg",
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(configPath), nil
		},
	})

	var dsPayload dataSourceProbeRequest
	dsPayload.Source.PageID = "tools"
	dsPayload.Source.SectionID = "tool-management"
	dsPayload.Source.ControlID = "tools"
	rawDS, _ := json.Marshal(dsPayload)
	dsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/datasource", bytes.NewReader(rawDS))
	dsReq.Host = "127.0.0.1:48201"
	dsReq.RemoteAddr = "127.0.0.1:54321"
	dsReq.Header.Set("X-GFC-Token", "tok-online-cfg")
	dsReq.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, dsReq)
	if rec.Code != http.StatusConflict {
		t.Fatalf("POST /api/datasource with online-only config status = %d, want 409 (body=%s)", rec.Code, rec.Body.String())
	}
	if _, err := os.Stat(markerFile); !os.IsNotExist(err) {
		t.Fatalf("Python fallback executed despite online-only --config path!")
	}
}

func TestRelativeConfigOverrideAdmitsAndExecutesSamePathWithWorkingDirectory(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub test")
	}
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := realServerTempDir(t)
	wsDir := realServerTempDir(t)
	workSubDir := filepath.Join(bundleDir, "subwork")
	if err := os.MkdirAll(workSubDir, 0o755); err != nil {
		t.Fatalf("mkdir subwork: %v", err)
	}
	// Put a local config.toml at bundleRoot and a distinct one inside workingDirectory.
	bundleConfig := filepath.Join(bundleDir, "custom.toml")
	workConfig := filepath.Join(workSubDir, "custom.toml")
	if err := os.WriteFile(bundleConfig, []byte("# bundle root\n"), 0o600); err != nil {
		t.Fatalf("write bundleConfig: %v", err)
	}
	if err := os.WriteFile(workConfig, []byte("# work dir\n"), 0o600); err != nil {
		t.Fatalf("write workConfig: %v", err)
	}
	t.Setenv("WGSEXTRACT_GUI_CONFIG_PATH", "custom.toml")

	// Write bundle with a non-root workingDirectory on the dataSource.
	wrapperBody := "#!/bin/sh\nprintf 'Error: WGS Extract bundle runtime is not installed at /missing/app.\\nRun the WGS Extract setup action before running commands.\\n' >&2\nexit 127\n"
	writeTestWGSExtractBundle(t, bundleDir, wrapperBody)
	manifestPath := filepath.Join(bundleDir, "manifest.json")
	rawManifest, err := os.ReadFile(manifestPath)
	if err != nil {
		t.Fatalf("read manifest: %v", err)
	}
	updatedManifest := strings.Replace(
		string(rawManifest),
		`"path": "scripts/run-wgsextract.sh",`,
		`"path": "scripts/run-wgsextract.sh", "workingDirectory": "subwork",`,
		1,
	)
	if err := os.WriteFile(manifestPath, []byte(updatedManifest), 0o644); err != nil {
		t.Fatalf("rewrite manifest: %v", err)
	}

	capturedArgFile := filepath.Join(realServerTempDir(t), "captured-config.txt")
	venvBin := filepath.Join(realServerTempDir(t), "bin")
	if err := os.MkdirAll(venvBin, 0o755); err != nil {
		t.Fatalf("mkdir venv bin: %v", err)
	}
	fakePy := filepath.Join(venvBin, "python")
	// Import probe calls python -c "import wgsextract_cli"; datasource fallback calls
	// python -m wgsextract_cli --config <path> ...
	fakePyBody := "#!/bin/sh\n" +
		"if [ \"$1\" = \"-c\" ]; then exit 0; fi\n" +
		"while [ $# -gt 0 ]; do\n" +
		"  if [ \"$1\" = \"--config\" ]; then\n" +
		"    printf '%s' \"$2\" > " + capturedArgFile + "\n" +
		"    break\n" +
		"  fi\n" +
		"  shift\n" +
		"done\n" +
		"printf '{\"ok\":true}\\n'\n"
	if err := os.WriteFile(fakePy, []byte(fakePyBody), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}
	if err := os.WriteFile(filepath.Join(venvBin, "wgsextract"), []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatalf("write sibling wgsextract: %v", err)
	}

	blockWorkConfig := true
	var checkedPaths []string
	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       bundleDir,
		WorkspaceDir:     wsDir,
		PythonExecutable: fakePy,
		ListenPort:       48201,
		APIToken:         "tok-rel-cfg",
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			checkedPaths = append(checkedPaths, filepath.Clean(p))
			return blockWorkConfig && filepath.Clean(p) == filepath.Clean(workConfig), nil
		},
	})

	postDS := func() *httptest.ResponseRecorder {
		var dsPayload dataSourceProbeRequest
		dsPayload.Source.PageID = "tools"
		dsPayload.Source.SectionID = "tool-management"
		dsPayload.Source.ControlID = "tools"
		rawDS, _ := json.Marshal(dsPayload)
		dsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/datasource", bytes.NewReader(rawDS))
		dsReq.Host = "127.0.0.1:48201"
		dsReq.RemoteAddr = "127.0.0.1:54321"
		dsReq.Header.Set("X-GFC-Token", "tok-rel-cfg")
		dsReq.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, dsReq)
		return rec
	}

	// 1. When subwork/custom.toml is online-only (even though bundleRoot/custom.toml is local),
	// admission MUST check subwork/custom.toml and refuse with 409 without running Python.
	rec := postDS()
	if rec.Code != http.StatusConflict {
		t.Fatalf("POST /api/datasource with online-only workingDir config status = %d, want 409 (body=%s)", rec.Code, rec.Body.String())
	}
	if _, err := os.Stat(capturedArgFile); !os.IsNotExist(err) {
		t.Fatalf("Python executed despite online-only workingDir config!")
	}

	// 2. When local, the admitted path MUST equal the exact absolute --config path executed.
	blockWorkConfig = false
	checkedPaths = nil
	rec = postDS()
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/datasource with local workingDir config status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
	}
	gotArgBytes, err := os.ReadFile(capturedArgFile)
	if err != nil {
		t.Fatalf("read captured --config arg: %v", err)
	}
	gotArg := string(gotArgBytes)
	wantAbsConfig, err := filepath.Abs(workConfig)
	if err != nil {
		t.Fatalf("abs workConfig: %v", err)
	}
	if gotArg != wantAbsConfig {
		t.Fatalf("executed --config = %q, want %q", gotArg, wantAbsConfig)
	}
	admittedExact := false
	for _, p := range checkedPaths {
		if p == wantAbsConfig {
			admittedExact = true
			break
		}
	}
	if !admittedExact {
		t.Fatalf("expected %q to be admitted by IsOnlineOnlyPath, checked=%v", wantAbsConfig, checkedPaths)
	}
}

func TestImportProbeDoesNotPermanentlyCacheCancellation(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub test")
	}
	fakePy := filepath.Join(t.TempDir(), "python")
	if err := os.WriteFile(fakePy, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}
	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       t.TempDir(),
		PythonExecutable: fakePy,
		ListenPort:       48201,
	})

	cancelledCtx, cancel := context.WithCancel(context.Background())
	cancel()
	if srv.probePythonImportsWgsextract(cancelledCtx, fakePy) {
		t.Fatalf("cancelled import probe unexpectedly succeeded")
	}
	if !srv.probePythonImportsWgsextract(context.Background(), fakePy) {
		t.Fatalf("healthy import probe after cancelled probe failed (negative-cached cancellation)")
	}

	// Real non-zero failure is cached transiently, and cleared by invalidateCLIRuntimeProbeCache.
	failingPy := filepath.Join(t.TempDir(), "failing-python")
	if err := os.WriteFile(failingPy, []byte("#!/bin/sh\nexit 1\n"), 0o755); err != nil {
		t.Fatalf("write failing python: %v", err)
	}
	if srv.probePythonImportsWgsextract(context.Background(), failingPy) {
		t.Fatalf("failing python probe unexpectedly succeeded")
	}
	if err := os.WriteFile(failingPy, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatalf("rewrite failing python: %v", err)
	}
	srv.invalidateCLIRuntimeProbeCache()
	if !srv.probePythonImportsWgsextract(context.Background(), failingPy) {
		t.Fatalf("probe after invalidateCLIRuntimeProbeCache failed")
	}
}

func TestImportProbeInvalidationRejectsInflightResult(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX import probe executable")
	}
	dir := t.TempDir()
	py := filepath.Join(dir, "python")
	entered := filepath.Join(dir, "entered")
	release := filepath.Join(dir, "release")
	script := "#!/bin/sh\ntouch '" + entered + "'\nwhile [ ! -e '" + release + "' ]; do sleep 0.01; done\nexit 0\n"
	if err := os.WriteFile(py, []byte(script), 0755); err != nil {
		t.Fatal(err)
	}
	srv := newBundleAssetTestServer(t, Config{BundleRoot: t.TempDir(), PythonExecutable: py, ListenPort: 48201})
	done := make(chan bool, 1)
	go func() { done <- srv.probePythonImportsWgsextract(context.Background(), py) }()
	defer os.WriteFile(release, nil, 0600)
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, err := os.Stat(entered); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("probe did not start")
		}
		time.Sleep(time.Millisecond)
	}
	srv.invalidateCLIRuntimeProbeCache()
	if err := os.WriteFile(release, nil, 0600); err != nil {
		t.Fatal(err)
	}
	select {
	case ok := <-done:
		if !ok {
			t.Fatal("successful probe was reported as unready after invalidation")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("probe did not finish")
	}
	srv.cliRuntimeProbeMu.Lock()
	cached := srv.cliRuntimeProbeDone
	srv.cliRuntimeProbeMu.Unlock()
	if cached {
		t.Fatal("invalidated in-flight probe repopulated cache")
	}
}

func TestConfiguredPythonFallbackRejectsTruncatedStdout(t *testing.T) {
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
	fakePyBody := `#!/bin/sh
if [ "$1" != -m ]; then exit 0; fi
printf diagnostic
dd if=/dev/zero bs=1048576 count=17 2>/dev/null | tr '\000' ' '
printf '{}'
`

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
	if rec.Code == http.StatusOK || !strings.Contains(rec.Body.String(), "truncated") {
		t.Fatalf("fallback accepted truncated response: status=%d body=%s", rec.Code, rec.Body.String())
	}
}
