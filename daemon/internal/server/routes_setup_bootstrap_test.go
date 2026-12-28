package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// Model the release workflow's unpublished-tag SHA install and Windows' optional
// activation capture. Run real step processes and the lifecycle observer's exact
// terminal-status check without downloading tools or changing a user's install.
func TestSetupBootstrapAfterInstall(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX simulation of the Windows lifecycle status contract")
	}
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Fatal(err)
	}
	for _, scenario := range []string{"unpublished-tag-sha", "uncaptured-detached", "standalone-older-cli", "failed-install", "optional-install-warning"} {
		t.Run(scenario, func(t *testing.T) {
			t.Setenv("WGSEXTRACT_APP_DIR", "")
			bundle, support, workspace := t.TempDir(), t.TempDir(), t.TempDir()
			app := filepath.Join(support, "runtime", "wgsextract-cli", "app")
			prefix := filepath.Join(app, ".pixi", "envs", "default")
			if scenario == "uncaptured-detached" {
				prefix = filepath.Join(support, "detached", "fixture-project", "envs", "default")
			}
			for _, dir := range []string{filepath.Join(bundle, "scripts"), filepath.Join(prefix, "bin"), filepath.Join(prefix, "conda-meta"), filepath.Join(app, ".pixi")} {
				if err := os.MkdirAll(dir, 0700); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.Symlink(python, filepath.Join(prefix, "bin", "python")); err != nil {
				t.Fatal(err)
			}
			record, _ := json.Marshal(map[string]string{"manifest_path": filepath.Join(app, "pixi.toml")})
			files := map[string]string{
				filepath.Join(prefix, "conda-meta", "pixi"):         string(record),
				filepath.Join(app, "pixi.toml"):                     "[workspace]\nname = 'fixture'\n",
				filepath.Join(app, ".pixi", "config.toml"):          fmt.Sprintf("detached-environments = %q\n", filepath.Join(support, "detached")),
				filepath.Join(bundle, "scripts", "release-tag.txt"): "v0.99.0-unpublished\n",
				filepath.Join(app, ".wgsextract-release-tag"):       "v0.17.2\n",
				filepath.Join(support, "settings.json"):             `{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}`,
			}
			installedVersion := "v0.99.0-unpublished"
			if scenario == "unpublished-tag-sha" {
				installedVersion = strings.Repeat("a", 40)
			}
			if scenario == "optional-install-warning" {
				installedVersion = "v0.17.2"
			}
			install := fmt.Sprintf("#!/bin/sh\nprintf '%%s\\n' '%s' > \"$WGSEXTRACT_GUI_APP_DATA/runtime/wgsextract-cli/app/.wgsextract-release-tag\"\n", installedVersion)
			if scenario == "uncaptured-detached" {
				install += "echo 'Activation capture failed; commands will continue through Pixi.' >&2\n"
			}
			if scenario == "failed-install" || scenario == "optional-install-warning" {
				install += "exit 1\n"
			}
			files[filepath.Join(bundle, "scripts", "setup-wgsextract-pixi.sh")] = install
			// Like the Windows wrapper, use the working detached interpreter even
			// without an activation record; daemon readiness cannot resolve that path.
			files[filepath.Join(bundle, "scripts", "bootstrap-reference-library.sh")] = fmt.Sprintf("#!/bin/sh\nset -eu\n'%s' -c 'print(\"reference step ran\")'\nprintf '%%s' \"$*\" > \"$WGSEXTRACT_GUI_USERS_WORKSPACE/bootstrap-args\"\n", filepath.Join(prefix, "bin", "python"))
			for path, data := range files {
				if err := os.WriteFile(path, []byte(data), 0700); err != nil {
					t.Fatal(err)
				}
			}
			steps := []runner.SetupStep{
				{ID: "install-wgsextract", Kind: "setupScript", Value: "scripts/setup-wgsextract-pixi.sh", ToolVersionFile: "scripts/release-tag.txt", InstalledVersionFile: "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag"},
				{ID: "bootstrap-reference-library", Kind: "setupScript", Value: "scripts/bootstrap-reference-library.sh"},
			}
			if scenario == "standalone-older-cli" {
				steps = steps[1:]
				// Keep the installed version requirement on the standalone plan too.
				steps[0].ToolVersionFile = "scripts/release-tag.txt"
				steps[0].InstalledVersionFile = "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag"
			}
			if scenario == "optional-install-warning" {
				steps[0].Optional = true
			}
			manifest := map[string]any{"id": "wgs-extract", "displayName": "WGS Extract", "setup": map[string]any{"steps": steps}, "pages": []any{map[string]any{"id": "main", "title": "Main", "sections": []any{}}}}
			raw, _ := json.Marshal(manifest)
			if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), raw, 0600); err != nil {
				t.Fatal(err)
			}
			logPath := filepath.Join(workspace, "installed-setup.ndjson")
			t.Setenv("WGSEXTRACT_GUI_SETUP_EVENTS_LOG", logPath)
			srv := newBundleAssetTestServer(t, Config{BundleRoot: bundle, WorkspaceDir: workspace, AppSupportDir: support, AppSettingsFilePath: filepath.Join(support, "settings.json"), ListenPort: 48201, APIToken: "tok-bootstrap"})
			rec := httptest.NewRecorder()
			automatic := scenario == "unpublished-tag-sha"
			body := fmt.Sprintf(`{"automatic":%t,"allowLargeDownload":true,"persistResult":true}`, automatic)
			req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(body))
			req.Host = "127.0.0.1:48201"
			req.RemoteAddr = "127.0.0.1:54321"
			req.Header.Set(auth.APITokenHeader, "tok-bootstrap")
			req.Header.Set("Content-Type", "application/json")
			srv.Handler().ServeHTTP(rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("setup HTTP %d: %s", rec.Code, rec.Body.String())
			}
			var complete runner.SetupSummary
			for _, line := range strings.Split(strings.TrimSpace(rec.Body.String()), "\n") {
				var event struct {
					Type   string          `json:"type"`
					Result json.RawMessage `json:"result"`
				}
				if err := json.Unmarshal([]byte(line), &event); err != nil {
					t.Fatal(err)
				}
				if event.Type == "complete" {
					if err := json.Unmarshal(event.Result, &complete); err != nil {
						t.Fatal(err)
					}
				}
			}
			args, ran := os.ReadFile(filepath.Join(workspace, "bootstrap-args"))
			if scenario == "optional-install-warning" && !strings.Contains(rec.Body.String(), `"status":"warning"`) {
				t.Fatalf("optional install did not warn: %s", rec.Body.String())
			}
			if scenario == "standalone-older-cli" || scenario == "failed-install" || scenario == "optional-install-warning" {
				if complete.Status != "failed" || !os.IsNotExist(ran) {
					t.Fatalf("unsafe bootstrap ran: %+v, %v", complete, ran)
				}
				if scenario != "failed-install" && !strings.Contains(complete.Error, "Run Setup") {
					t.Fatalf("missing Setup advice: %+v", complete)
				}
				return
			}
			if complete.Status != "ok" || len(complete.Results) != 2 {
				t.Fatalf("lifecycle rejects setup: %+v\n%s", complete, rec.Body.String())
			}
			for _, result := range complete.Results {
				if result.Status != "ok" {
					t.Fatalf("lifecycle rejects step: %+v", result)
				}
			}
			expectedArgs := "--allow-large-download"
			if automatic {
				expectedArgs = ""
			}
			if ran != nil || string(args) != expectedArgs {
				t.Fatalf("bootstrap arguments: %q, %v", args, ran)
			}
			log, err := os.ReadFile(logPath)
			if err != nil || !strings.Contains(string(log), `"status":"ok"`) {
				t.Fatalf("lifecycle event log: %s, %v", log, err)
			}
		})
	}
}

func TestSetupPersistenceFailureBeforeTerminalSuccess(t *testing.T) {
	bundle := t.TempDir()
	raw := `{"id":"test","displayName":"Test","setup":{"steps":[]},"pages":[{"id":"main","title":"Main","sections":[]}]}`
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
	srv := newBundleAssetTestServer(t, Config{BundleRoot: bundle, WorkspaceDir: t.TempDir(), AppSupportDir: t.TempDir(), ListenPort: 48201, APIToken: "tok-persist"})
	if err := srv.updateAppSettingsMap(func(m map[string]any) { m["networkConsent"] = "accepted"; m["networkMode"] = "full" }); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(bundle, "state.json"), 0700); err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(`{"persistResult":true}`))
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(auth.APITokenHeader, "tok-persist")
	req.Header.Set("Content-Type", "application/json")
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != 200 {
		t.Fatalf("setup status=%d: %s", rec.Code, rec.Body)
	}
	var terminalCount int
	for _, line := range strings.Split(strings.TrimSpace(rec.Body.String()), "\n") {
		var ev struct {
			Type   string         `json:"type"`
			Result map[string]any `json:"result"`
		}
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatal(err)
		}
		if ev.Type == "complete" {
			terminalCount++
			if ev.Result["persistenceError"] == nil {
				t.Errorf("missing persistence error: %s", line)
			}
			if ev.Result["status"] != "ok" {
				t.Errorf("installation status changed: %s", line)
			}
		}
	}
	if terminalCount != 1 {
		t.Fatalf("terminal count=%d: %s", terminalCount, rec.Body)
	}
}

type setupCacheCheckingWriter struct {
	*httptest.ResponseRecorder
	server           *Server
	cachedAtComplete bool
}

func (w *setupCacheCheckingWriter) Write(p []byte) (int, error) {
	if strings.Contains(string(p), `"type":"complete"`) {
		w.server.cliRuntimeProbeMu.Lock()
		w.cachedAtComplete = w.server.cliRuntimeProbeDone
		w.server.cliRuntimeProbeMu.Unlock()
	}
	return w.ResponseRecorder.Write(p)
}

func TestSetupInvalidatesRuntimeBeforeTerminalEvent(t *testing.T) {
	bundle := t.TempDir()
	raw := `{"id":"test","displayName":"Test","setup":{"steps":[]},"pages":[]}`
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
	srv := newBundleAssetTestServer(t, Config{BundleRoot: bundle, WorkspaceDir: t.TempDir(), ListenPort: 48201, APIToken: "tok-cache"})
	if err := srv.updateAppSettingsMap(func(m map[string]any) { m["networkConsent"] = "accepted"; m["networkMode"] = "full" }); err != nil {
		t.Fatal(err)
	}
	srv.cliRuntimeProbeDone = true
	rec := &setupCacheCheckingWriter{ResponseRecorder: httptest.NewRecorder(), server: srv}
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(`{}`))
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(auth.APITokenHeader, "tok-cache")
	req.Header.Set("Content-Type", "application/json")
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"type":"complete"`) {
		t.Fatalf("setup response: %d %s", rec.Code, rec.Body)
	}
	if rec.cachedAtComplete {
		t.Fatal("runtime cache was still populated at terminal event")
	}
}
