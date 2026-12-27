package server_test

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

// TestHelperManagedUpstreamProcess is re-executed by TestManagedJobServerRestartWiredToAllowedRoots
// to simulate a real Python `wgsextract serve --ready-json` subprocess that reads config.toml at startup.
func TestHelperManagedUpstreamProcess(t *testing.T) {
	if os.Getenv("GO_WANT_MANAGED_UPSTREAM") != "1" {
		return
	}
	cfgPath := os.Getenv("HELPER_CONFIG_TOML")
	token := fmt.Sprintf("managed-tok-%d-%d", os.Getpid(), time.Now().UnixNano())

	readRoots := func() []string {
		raw, err := os.ReadFile(cfgPath)
		if err != nil {
			return []string{}
		}
		var doc map[string]any
		if toml.Unmarshal(raw, &doc) != nil {
			return []string{}
		}
		var out []string
		if arr, ok := doc["server_allowed_paths"].([]any); ok {
			for _, item := range arr {
				if s, ok := item.(string); ok {
					out = append(out, s)
				}
			}
		}
		return out
	}
	// Snapshot roots at process startup (just like the real Python job server!).
	startupRoots := readRoots()

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		os.Exit(1)
	}
	port := ln.Addr().(*net.TCPAddr).Port

	mux := http.NewServeMux()
	mux.HandleFunc("/v1", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"allowed_paths": startupRoots,
			"pid":           os.Getpid(),
		})
	})
	mux.HandleFunc("/v1/jobs", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"jobs": []any{}})
	})
	mux.HandleFunc("/v1/system", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"pid":           os.Getpid(),
			"allowed_paths": startupRoots,
		})
	})

	srv := &http.Server{Handler: mux}
	go func() {
		_ = srv.Serve(ln)
	}()

	fmt.Fprintf(os.Stderr, "Token: %s\n", token)
	ready, _ := json.Marshal(map[string]any{
		"url":                 fmt.Sprintf("http://127.0.0.1:%d/v1", port),
		"token":               token,
		"pid":                 os.Getpid(),
		"client_job_ids":      true,
		"destructive_allowed": false,
	})
	fmt.Println(string(ready))
	select {}
}

func writeTestClassicBundle(t *testing.T) string {
	t.Helper()
	bundleDir := t.TempDir()
	for _, sub := range []string{"pages", "scripts", "strings"} {
		if err := os.MkdirAll(filepath.Join(bundleDir, sub), 0o755); err != nil {
			t.Fatal(err)
		}
	}

	if err := os.WriteFile(filepath.Join(bundleDir, "strings", "strings.en.toml"), []byte("[language]\nname = \"English\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "strings", "strings.de.toml"), []byte("[language]\nname = \"Deutsch\"\naiTranslated = true\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	manifestJSON := `{
  // JSONC comment to test comment stripping
  "id": "wgs-extract",
  "version": "1.0.0-test",
  "defaultLocalizationCode": "en",
  "setup": {
    "problemReport": {
      "url": "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml",
      "field": "diagnostics"
    },
    "steps": [
      {
        "id": "check-hello",
        "kind": "setupScript",
        "label": "Check Hello",
        "value": "scripts/setup-hello.sh"
      }
    ]
  },
  "uninstall": {
    "steps": [
      {
        "id": "clean-hello",
        "kind": "setupScript",
        "label": "Clean Hello",
        "value": "scripts/setup-hello.sh"
      }
    ]
  },
  "resultDocument": {
    "format": "wgsextract.result/1",
    "executables": ["{{bundleRoot}}/scripts/run-action.sh"],
    "arguments": ["--result-file", "{{resultDocumentPath}}"]
  },
  "pages": ["tools.json", "settings.json"]
}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o644); err != nil {
		t.Fatal(err)
	}

	toolsPage := `{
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
          "dataSource": {
            "path": "scripts/deps-list.sh",
            "transform": {
              "module": "transforms/tools.mjs",
              "export": "items"
            }
          },
          "rowActions": [
            {
              "id": "tool-install",
              "title": "Install",
              "command": {
                "executable": "{{bundleRoot}}/scripts/run-action.sh",
                "arguments": ["install", "{{row.tool}}"]
              }
            },
            {
              "id": "tool-uninstall",
              "title": "Uninstall",
              "command": {
                "executable": "{{bundleRoot}}/scripts/run-action.sh",
                "arguments": ["uninstall", "{{row.tool}}"]
              }
            }
          ]
        }
      ],
      "actions": [
        {
          "id": "quick-run",
          "title": "Quick Run",
          "command": {
            "executable": "{{bundleRoot}}/scripts/run-action.sh",
            "arguments": ["{{sample}}"]
          }
        },
        {
          "id": "slow-run",
          "title": "Slow Run",
          "command": {
            "executable": "{{bundleRoot}}/scripts/slow.sh",
            "arguments": []
          }
        }
      ]
    }
  ]
}`
	if err := os.WriteFile(filepath.Join(bundleDir, "pages", "tools.json"), []byte(toolsPage), 0o644); err != nil {
		t.Fatal(err)
	}

	settingsPage := `{
  "id": "settings",
  "title": "Settings",
  "sections": [
    {
      "id": "main",
      "title": "Main",
      "controls": [
        {
          "id": "cli_config",
          "kind": "configEditor",
          "configFile": { "path": "{{usersWorkspace}}/config.toml" },
          "settings": [
            { "id": "output_directory", "key": "output_directory", "kind": "path", "value": "" },
            { "id": "keep_awake", "key": "keep_awake", "kind": "boolean", "value": false }
          ]
        }
      ]
    }
  ]
}`
	if err := os.WriteFile(filepath.Join(bundleDir, "pages", "settings.json"), []byte(settingsPage), 0o644); err != nil {
		t.Fatal(err)
	}

	if runtime.GOOS != "windows" {
		depsScript := `#!/bin/sh
cat <<'EOF'
{
  "details": {
    "tools": [
      {"name": "samtools", "group": "mandatory", "status": "installed", "version": "1.20", "path": "/usr/bin/samtools", "used_by": ["bam info"]},
      {"name": "bcftools", "group": "optional", "status": "missing", "version": "", "path": "", "can_install": true, "used_by": ["vcf"]}
    ]
  }
}
EOF
`
		if err := os.WriteFile(filepath.Join(bundleDir, "scripts", "deps-list.sh"), []byte(depsScript), 0o755); err != nil {
			t.Fatal(err)
		}
		cardFile := filepath.Join(bundleDir, "report.card.html")
		if err := os.WriteFile(cardFile, []byte("<html><body>Result Card OK</body></html>"), 0o644); err != nil {
			t.Fatal(err)
		}
		actionScript := fmt.Sprintf(`#!/bin/sh
echo "hello:$1"
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--result-file" ]; then
    out="$2"
    shift 2
    continue
  fi
  shift
done
if [ -n "$out" ]; then
  printf '{"schema":"wgsextract.result/1","status":"ok","command":"quick-run","exit_code":0,"outputs":[{"path":%q,"role":"result_card","kind":"html","exists":true}]}\n' > "$out"
fi
`, cardFile)
		if err := os.WriteFile(filepath.Join(bundleDir, "scripts", "run-action.sh"), []byte(actionScript), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(bundleDir, "scripts", "slow.sh"), []byte("#!/bin/sh\necho started\nsleep 30\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(bundleDir, "scripts", "setup-hello.sh"), []byte("#!/bin/sh\necho setup-ok\n"), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return bundleDir
}

func TestManagedJobServerRestartWiredToAllowedRoots(t *testing.T) {
	t.Parallel()
	wsDir := t.TempDir()
	cfgPath := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("server_allowed_paths = []\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	extraFolder := t.TempDir()
	canonExtra, err := filepath.EvalSymlinks(extraFolder)
	if err != nil {
		t.Fatal(err)
	}

	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})
	mgr := jobserver.NewManager(jobserver.Options{
		Spec: jobserver.Spec{
			Command: runner.CommandSpec{
				Executable: exe,
				Arguments:  []string{"-test.run=^TestHelperManagedUpstreamProcess$"},
			},
			StartupTimeout: 10 * time.Second,
		},
		BundleRoot:     t.TempDir(),
		UsersWorkspace: wsDir,
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv: map[string]string{
			"GO_WANT_MANAGED_UPSTREAM": "1",
			"HELPER_CONFIG_TOML":       cfgPath,
		},
	})

	initialAddr, err := mgr.EnsureStarted(context.Background())
	if err != nil {
		t.Fatalf("initial managed job server start failed: %v", err)
	}

	token := strings.Repeat("a", 32)
	srv, err := server.New(server.Config{
		APIToken:         token,
		ConfigFilePath:   cfgPath,
		WorkspaceDir:     wsDir,
		ProcessManager:   pm,
		JobServerManager: mgr,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	doReq := func(method, path string, body any) *http.Response {
		t.Helper()
		var r io.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			r = bytes.NewReader(b)
		}
		req, _ := http.NewRequest(method, ts.URL+path, r)
		req.Header.Set(auth.APITokenHeader, token)
		if method == http.MethodPost {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", method, path, err)
		}
		return resp
	}

	// 1. Verify /v1/system initially hits initialAddr PID with empty allowed_paths.
	resp := doReq(http.MethodGet, "/v1/system", nil)
	var sys1 struct {
		PID          int      `json:"pid"`
		AllowedPaths []string `json:"allowed_paths"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&sys1)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || sys1.PID != initialAddr.PID || len(sys1.AllowedPaths) != 0 {
		t.Fatalf("initial /v1/system unexpected: status=%d body=%+v", resp.StatusCode, sys1)
	}

	// 2. Call POST /api/next/settings/allowed-roots (action: "add") -> triggers applyAllowedRoots ->
	//    stops initial managed job server subprocess, spawns a NEW subprocess reading updated config.toml,
	//    and swaps Server's upstream atomically!
	realTarget, _ := auth.RealPathAllowingMissing(cfgPath)
	resp = doReq(http.MethodPost, "/api/next/settings/allowed-roots", map[string]any{
		"path":                   cfgPath,
		"target":                 realTarget,
		"action":                 "add",
		"expected":               []string{},
		"folder":                 extraFolder,
		"confirmedCanonicalPath": canonExtra,
	})
	var rootsResp struct {
		AllowedRoots         []string `json:"allowedRoots"`
		RootsRestartRequired bool     `json:"rootsRestartRequired"`
		RootsRestartFailed   bool     `json:"rootsRestartFailed"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&rootsResp)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("allowed-roots add failed: status=%d", resp.StatusCode)
	}
	if rootsResp.RootsRestartRequired || rootsResp.RootsRestartFailed {
		t.Fatalf("expected immediate applied restart, got %+v", rootsResp)
	}
	if len(rootsResp.AllowedRoots) != 1 || rootsResp.AllowedRoots[0] != canonExtra {
		t.Fatalf("unexpected allowedRoots: %+v", rootsResp.AllowedRoots)
	}

	// 3. Verify /v1/system now hits the NEW restarted subprocess PID with canonExtra in allowed_paths!
	resp = doReq(http.MethodGet, "/v1/system", nil)
	var sys2 struct {
		PID          int      `json:"pid"`
		AllowedPaths []string `json:"allowed_paths"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&sys2)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || sys2.PID == initialAddr.PID || len(sys2.AllowedPaths) != 1 || sys2.AllowedPaths[0] != canonExtra {
		t.Fatalf("expected restarted managed job server with updated allowed_paths, got status=%d sys=%+v (initialPID=%d)", resp.StatusCode, sys2, initialAddr.PID)
	}

	// 4. Verify POST /api/next/setup/job-server returns startup log without any bearer token.
	resp = doReq(http.MethodPost, "/api/next/setup/job-server", map[string]any{})
	rawLog, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(rawLog), `"ready"`) {
		t.Fatalf("unexpected /api/next/setup/job-server: status=%d body=%s", resp.StatusCode, rawLog)
	}
	if strings.Contains(string(rawLog), "managed-tok-") {
		t.Fatalf("/api/next/setup/job-server leaked bearer token: %s", rawLog)
	}
}

// Pause the first output write until the run's cancellation callback sets its deadline.
type stopDuringOutputWriter struct {
	*httptest.ResponseRecorder
	stop     func()
	deadline chan time.Time
}

func (w *stopDuringOutputWriter) SetWriteDeadline(deadline time.Time) error {
	select {
	case w.deadline <- deadline:
	default:
	}
	return nil
}

func (w *stopDuringOutputWriter) Write(p []byte) (int, error) {
	if w.deadline == nil && bytes.Contains(p, []byte(`"type":"output"`)) {
		w.deadline = make(chan time.Time, 1)
		w.stop()
		select {
		case deadline := <-w.deadline:
			if !deadline.IsZero() && !deadline.After(time.Now()) {
				return 0, os.ErrDeadlineExceeded
			}
		case <-time.After(3 * time.Second):
			return 0, os.ErrDeadlineExceeded
		}
	}
	return w.ResponseRecorder.Write(p)
}

func TestClassicRunStopDuringOutputDeliversCancelled(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell script fixture test runs on Unix")
	}
	token := strings.Repeat("b", 32)
	srv, err := server.New(server.Config{
		APIToken:     token,
		ListenPort:   48201,
		BundleRoot:   writeTestClassicBundle(t),
		WorkspaceDir: t.TempDir(),
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	post := func(w http.ResponseWriter, path, body string) {
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201"+path, strings.NewReader(body))
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		srv.Handler().ServeHTTP(w, auth.WithLocalPort(req, 48201))
	}
	w := &stopDuringOutputWriter{ResponseRecorder: httptest.NewRecorder()}
	w.stop = func() {
		rec := httptest.NewRecorder()
		post(rec, "/api/run/stop", `{"runID":"slow"}`)
		if rec.Code != http.StatusOK {
			t.Errorf("stop: %d %s", rec.Code, rec.Body)
		}
	}
	post(w, "/api/run/stream", `{"action":{"pageID":"tools","sectionID":"tool-management","actionID":"slow-run"},"runID":"slow"}`)
	if w.deadline == nil || !strings.Contains(w.Body.String(), `"type":"cancelled"`) {
		t.Fatalf("expected cancelled after stopping during output, got:\n%s", w.Body)
	}
}

func TestClassicRoutesActionTransformCancelAndBundleLifecycle(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("shell script fixture test runs on Unix")
	}

	bundleDir := writeTestClassicBundle(t)
	bundleDir2 := writeTestClassicBundle(t)
	wsDir := t.TempDir()
	cfgPath := filepath.Join(wsDir, "config.toml")
	appSettingsPath := filepath.Join(t.TempDir(), "settings.json")

	var (
		openedMu   sync.Mutex
		openedCmds []opener.Command
	)
	token := strings.Repeat("b", 32)
	srv, err := server.New(server.Config{
		APIToken:            token,
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		ConfigFilePath:      cfgPath,
		AppSettingsFilePath: appSettingsPath,
		AppVersion:          "0.99.0-test",
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			openedMu.Lock()
			openedCmds = append(openedCmds, cmd)
			openedMu.Unlock()
			return nil
		},
		ToolsInventoryProvider: func(_ context.Context, _ bool) (map[string]any, error) {
			return map[string]any{
				"status": "ok",
				"tools": []any{
					map[string]any{
						"name":         "bcftools",
						"group":        "optional",
						"status":       "missing",
						"canInstall":   true,
						"canUninstall": false,
					},
				},
			}, nil
		},
		WorkspaceMoveFunc: func(_ context.Context, target server.WorkspaceMoveTarget, emit func(map[string]any)) (string, error) {
			emit(map[string]any{"type": "progress", "folder": target.Folder})
			return "", nil
		},
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	postJSON := func(path string, body any, extraHeaders map[string]string) *http.Response {
		t.Helper()
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		for k, v := range extraHeaders {
			req.Header.Set(k, v)
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST %s: %v", path, err)
		}
		return resp
	}
	getReq := func(path string) *http.Response {
		t.Helper()
		req, _ := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		req.Header.Set(auth.APITokenHeader, token)
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("GET %s: %v", path, err)
		}
		return resp
	}

	// 1. GET /api/locales & GET /api/manifest.
	resp := getReq("/api/locales")
	var locResp struct {
		Default string `json:"defaultLocalizationCode"`
		Options []struct {
			Code           string `json:"code"`
			DisplayName    string `json:"displayName"`
			IsAITranslated bool   `json:"isAITranslated"`
		} `json:"options"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&locResp)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || locResp.Default != "en" || len(locResp.Options) < 2 {
		t.Fatalf("unexpected /api/locales: status=%d body=%+v", resp.StatusCode, locResp)
	}

	resp = getReq("/api/manifest")
	var manifestResp map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&manifestResp)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || manifestResp["bundleRoot"] != bundleDir || manifestResp["appVersion"] != "0.99.0-test" {
		t.Fatalf("unexpected /api/manifest: status=%d body=%+v", resp.StatusCode, manifestResp)
	}

	// 2. POST /api/datasource -> pipes through daemon/internal/classic transforms/tools.mjs (items).
	resp = postJSON("/api/datasource", map[string]any{
		"source": map[string]any{"pageID": "tools", "sectionID": "tool-management", "controlID": "tools"},
	}, nil)
	var dsResp map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&dsResp)
	resp.Body.Close()
	items, _ := dsResp["items"].([]any)
	if resp.StatusCode != http.StatusOK || len(items) != 2 {
		t.Fatalf("expected 2 classic-transformed tool items, got status=%d body=%+v", resp.StatusCode, dsResp)
	}

	// 3. POST /api/run/stream with SSE (`Accept: text/event-stream`) + resultDocument + /api/result/card.
	resp = postJSON("/api/run/stream", map[string]any{
		"action": map[string]any{"pageID": "tools", "sectionID": "tool-management", "actionID": "quick-run"},
		"context": map[string]any{
			"fieldValues": map[string]any{"sample": "HG002"},
		},
		"runID": "run-sse-1",
	}, map[string]string{"Accept": "text/event-stream"})
	sseBody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(resp.Header.Get("Content-Type"), "text/event-stream") {
		t.Fatalf("expected 200 text/event-stream, got %d %q", resp.StatusCode, resp.Header.Get("Content-Type"))
	}
	sseText := string(sseBody)
	for _, want := range []string{"event: start", "event: stop-available", "hello:HG002", "event: complete", "wgsextract.result/1"} {
		if !strings.Contains(sseText, want) {
			t.Fatalf("expected SSE stream to contain %q, got:\n%s", want, sseText)
		}
	}

	// Result card emitted by quick-run is now authorized for POST /api/result/card!
	cardPath := filepath.Join(bundleDir, "report.card.html")
	resp = postJSON("/api/result/card", map[string]any{"path": cardPath}, nil)
	var cardResp map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&cardResp)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(fmt.Sprint(cardResp["html"]), "Result Card OK") {
		t.Fatalf("expected authorized result card, got status=%d body=%+v", resp.StatusCode, cardResp)
	}

	// Unauthorized file is rejected on /api/result/card.
	resp = postJSON("/api/result/card", map[string]any{"path": filepath.Join(bundleDir, "manifest.json")}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for unauthorized /api/result/card, got %d", resp.StatusCode)
	}

	// 4. POST /api/run/stream + POST /api/run/stop cancels slow-run via process-group kill.
	streamDone := make(chan string, 1)
	startedCh := make(chan struct{}, 1)
	go func() {
		resp := postJSON("/api/run/stream", map[string]any{
			"action": map[string]any{"pageID": "tools", "sectionID": "tool-management", "actionID": "slow-run"},
			"runID":  "run-cancel-1",
		}, nil)
		defer resp.Body.Close()
		var buf strings.Builder
		sc := bufio.NewScanner(resp.Body)
		signaled := false
		for sc.Scan() {
			line := sc.Text()
			buf.WriteString(line + "\n")
			if !signaled && strings.Contains(line, `"stop-available"`) {
				signaled = true
				startedCh <- struct{}{}
			}
		}
		streamDone <- buf.String()
	}()
	select {
	case <-startedCh:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for slow-run stop-available")
	}
	stopResp := postJSON("/api/run/stop", map[string]any{"runID": "run-cancel-1"}, nil)
	stopResp.Body.Close()
	if stopResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/run/stop status = %d", stopResp.StatusCode)
	}
	select {
	case out := <-streamDone:
		if !strings.Contains(out, `"type":"cancelled"`) {
			t.Fatalf("expected cancelled event after /api/run/stop, got:\n%s", out)
		}
	case <-time.After(4 * time.Second):
		t.Fatal("timed out waiting for cancelled slow-run stream to finish")
	}

	// 5. POST /api/config/save & /api/config/load (and extension guard refusal on .sh).
	resp = postJSON("/api/config/save", map[string]any{
		"controlID": "cli_config",
		"values":    map[string]any{"keep_awake": true, "output_directory": "{{usersWorkspace}}/out"},
	}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/config/save status = %d", resp.StatusCode)
	}
	resp = postJSON("/api/config/load", map[string]any{"controlID": "cli_config"}, nil)
	var cfgLoad struct {
		Values map[string]any `json:"values"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&cfgLoad)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || cfgLoad.Values["keep_awake"] != true {
		t.Fatalf("unexpected /api/config/load: status=%d body=%+v", resp.StatusCode, cfgLoad)
	}
	resp = postJSON("/api/config/save", map[string]any{
		"controlID": "cli_config",
		"path":      filepath.Join(wsDir, "evil.sh"),
		"values":    map[string]any{"keep_awake": false},
	}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 when saving config with mismatched extension, got %d", resp.StatusCode)
	}

	// 6. POST /api/state/save enforces bundleGeneration (412 on mismatch).
	resp = postJSON("/api/state/save", map[string]any{
		"bundleGeneration": 99,
		"state":            map[string]any{"uiMode": "advanced"},
	}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusPreconditionFailed {
		t.Fatalf("expected 412 on stale bundleGeneration, got %d", resp.StatusCode)
	}
	resp = postJSON("/api/state/save", map[string]any{
		"bundleGeneration": 0,
		"state":            map[string]any{"uiMode": "advanced"},
	}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on current bundleGeneration, got %d", resp.StatusCode)
	}

	// 7. POST /api/network-settings + POST /api/setup/stream + POST /api/setup/report-problem + POST /api/next/setup.
	resp = postJSON("/api/network-settings", map[string]any{"mode": "full", "consent": "accepted"}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/network-settings status = %d", resp.StatusCode)
	}
	resp = postJSON("/api/next/setup", map[string]any{}, nil)
	var nextSetup struct {
		Revision int64 `json:"revision"`
		Steps    []any `json:"steps"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&nextSetup)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || len(nextSetup.Steps) != 1 {
		t.Fatalf("unexpected /api/next/setup: status=%d body=%+v", resp.StatusCode, nextSetup)
	}

	resp = postJSON("/api/setup/stream", map[string]any{"setupRevision": nextSetup.Revision, "persistResult": true}, nil)
	setupOut, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(setupOut), `"status":"ok"`) {
		t.Fatalf("unexpected /api/setup/stream: status=%d body=%s", resp.StatusCode, setupOut)
	}

	resp = postJSON("/api/next/setup/tool/stream", map[string]any{
		"tool":          "bcftools",
		"action":        "install",
		"setupRevision": nextSetup.Revision,
		"allowDownload": true,
	}, nil)
	toolOut, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(toolOut), `"type":"complete"`) {
		t.Fatalf("unexpected /api/next/setup/tool/stream: status=%d body=%s", resp.StatusCode, toolOut)
	}

	resp = postJSON("/api/setup/report-problem", map[string]any{"title": "Bug", "details": "Repro"}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/setup/report-problem status = %d", resp.StatusCode)
	}
	openedMu.Lock()
	if len(openedCmds) != 1 || !strings.Contains(strings.Join(openedCmds[0].Args, " "), "github.com/WGSExtract/wgsextract-cli/issues/new") {
		t.Fatalf("expected detached opener to launch problem report URL, got %+v", openedCmds)
	}
	openedMu.Unlock()

	// 8. POST /api/workspace-location/move streams progress + complete and bumps bundleGeneration.
	movedWS := t.TempDir()
	resp = postJSON("/api/workspace-location/move", map[string]any{"folder": movedWS}, nil)
	moveOut, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(moveOut), `"type":"complete"`) {
		t.Fatalf("unexpected /api/workspace-location/move: status=%d body=%s", resp.StatusCode, moveOut)
	}
	if srv.ActiveWorkspaceDir() != movedWS {
		t.Fatalf("expected activeWorkspaceDir %q after move, got %q", movedWS, srv.ActiveWorkspaceDir())
	}

	// 9. POST /api/bundle/load refuses unpicked path (403) and succeeds once authorized via picker.
	resp = postJSON("/api/bundle/load", map[string]any{"path": bundleDir2}, nil)
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for unpicked bundle path, got %d", resp.StatusCode)
	}
	srv.RememberPickedBundle(bundleDir2)
	resp = postJSON("/api/bundle/load", map[string]any{"path": bundleDir2}, nil)
	var loadResp struct {
		BundleRoot       string `json:"bundleRoot"`
		BundleGeneration int64  `json:"bundleGeneration"`
		SetupRevision    int64  `json:"setupRevision"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&loadResp)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || loadResp.BundleRoot != bundleDir2 || loadResp.BundleGeneration != 2 || loadResp.SetupRevision != 1 {
		t.Fatalf("unexpected /api/bundle/load: status=%d body=%+v", resp.StatusCode, loadResp)
	}
}

func TestRemoteSessionRefusalOnAllDesktopOnlyClassicRoutes(t *testing.T) {
	t.Parallel()
	bundleDir := writeTestClassicBundle(t)
	hashFn := func(password string) (string, error) {
		if err := auth.ValidateRemotePassword(password); err != nil {
			return "", err
		}
		sum := sha256.Sum256(append([]byte("fast-slice3:"), []byte(password)...))
		return fmt.Sprintf("scrypt$ln=15,r=8,p=1$%s$%s",
			base64.RawURLEncoding.EncodeToString([]byte("0123456789abcdef")),
			base64.RawURLEncoding.EncodeToString(sum[:]),
		), nil
	}
	fastCrypto := auth.PasswordCrypto{
		Hash: hashFn,
		Verify: func(password, storedHash string) bool {
			expected, err := hashFn(password)
			return err == nil && expected == storedHash
		},
	}
	pwHash, err := fastCrypto.Hash("remote-test-pass-123456")
	if err != nil {
		t.Fatal(err)
	}

	srv, err := server.New(server.Config{
		APIToken:           strings.Repeat("r", 32),
		BundleRoot:         bundleDir,
		WorkspaceDir:       t.TempDir(),
		RemotePasswordHash: pwHash,
		PasswordCrypto:     &fastCrypto,
		SessionsFilePath:   filepath.Join(t.TempDir(), "remote-sessions.json"),
		ExtraHostnames:     []string{"127.0.0.1"},
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	// Serve via remote-listener-tagged handler so wgse_session authenticates as a remote session.
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	defer ts.Close()
	remotePort := ts.Listener.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(remotePort)

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// Login to obtain a valid remote session cookie.
	loginReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/remote-access/login", strings.NewReader(`{"password":"remote-test-pass-123456"}`))
	loginReq.Header.Set("Content-Type", "application/json")
	loginResp, err := client.Do(loginReq)
	if err != nil {
		t.Fatalf("remote login: %v", err)
	}
	var sessionCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}
	loginResp.Body.Close()
	if loginResp.StatusCode != http.StatusOK || sessionCookie == "" {
		t.Fatalf("expected 200 + wgse_session cookie on remote login, got status=%d", loginResp.StatusCode)
	}

	// 1. GET /api/locales IS allowed for authenticated remote sessions.
	locReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/locales", nil)
	locReq.Header.Set("Cookie", sessionCookie)
	locResp, err := client.Do(locReq)
	if err != nil {
		t.Fatalf("remote GET /api/locales: %v", err)
	}
	locResp.Body.Close()
	if locResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on remote GET /api/locales, got %d", locResp.StatusCode)
	}

	// 2. EVERY desktop-only Classic/setup/bundle/workspace route MUST be refused with 403 remote_forbidden!
	desktopOnly := []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/api/manifest"},
		{http.MethodGet, "/api/network-settings"},
		{http.MethodPost, "/api/network-settings"},
		{http.MethodPost, "/api/datasource"},
		{http.MethodPost, "/api/existing-output"},
		{http.MethodPost, "/api/run/stream"},
		{http.MethodPost, "/api/run/stop"},
		{http.MethodPost, "/api/run/detach"},
		{http.MethodPost, "/api/precheck"},
		{http.MethodPost, "/api/file-state"},
		{http.MethodPost, "/api/result/card"},
		{http.MethodPost, "/api/bundle/load"},
		{http.MethodPost, "/api/state/save"},
		{http.MethodPost, "/api/config/load"},
		{http.MethodPost, "/api/config/save"},
		{http.MethodPost, "/api/setup/stream"},
		{http.MethodPost, "/api/uninstall/stream"},
		{http.MethodPost, "/api/setup/report-problem"},
		{http.MethodPost, "/api/next/setup"},
		{http.MethodPost, "/api/next/setup/tool/stream"},
		{http.MethodPost, "/api/next/setup/job-server"},
		{http.MethodPost, "/api/workspace-location/move"},
	}

	for _, tc := range desktopOnly {
		var body io.Reader
		if tc.method == http.MethodPost {
			body = strings.NewReader("{}")
		}
		req, _ := http.NewRequest(tc.method, ts.URL+tc.path, body)
		req.Header.Set("Cookie", sessionCookie)
		if tc.method == http.MethodPost {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("remote %s %s: %v", tc.method, tc.path, err)
		}
		var errBody struct {
			Code string `json:"code"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&errBody)
		resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden || errBody.Code != "remote_forbidden" {
			t.Fatalf("SECURITY: remote %s %s expected 403 remote_forbidden, got %d %q", tc.method, tc.path, resp.StatusCode, errBody.Code)
		}
	}
}
