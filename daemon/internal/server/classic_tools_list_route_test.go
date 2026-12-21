package server_test

import (
	"bytes"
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

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

const classicToolsListFixture = `{
  "schema": "wgsextract.result/1",
  "command": "tools list",
  "details": {
    "tools": [
      {"name": "samtools", "group": "mandatory", "status": "installed", "version": "samtools 1.20", "path": "/usr/bin/samtools", "used_by": ["bam info"]},
      {"name": "freebayes", "group": "optional", "status": "installed", "version": "Error: libfoo missing", "path": "/opt/freebayes", "used_by": []},
      {"name": "gatk", "group": "optional", "status": "missing", "version": "", "path": "", "can_install": true, "note": "Install from Tools.", "used_by": []},
      {"name": "bad/name!", "group": "optional", "status": "missing", "path": "", "used_by": []}
    ],
    "host": {"os": "TestOS", "architecture": "x64", "cpu_cores": 2, "cpu_threads": 4}
  }
}
`

// writeClassicToolsListBundle is a Classic bundle whose Tools table and variant-caller matrix
// both read `run-wgsextract.sh --json tools list`; the script counts its runs in runs.log.
func writeClassicToolsListBundle(t *testing.T) string {
	t.Helper()
	bundleDir := t.TempDir()
	for _, sub := range []string{"pages", "scripts", "strings"} {
		if err := os.MkdirAll(filepath.Join(bundleDir, sub), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	files := map[string]string{
		"strings/strings.en.toml": "[language]\nname = \"English\"\n",
		"manifest.json":           `{"id": "wgs-extract", "version": "1.0.0-test", "defaultLocalizationCode": "en", "pages": ["tools.json", "extract.json"]}`,
		"pages/tools.json": `{"id": "tools", "title": "Tools", "sections": [{"id": "tool-management", "title": "Tools",
  "controls": [{"id": "tools", "kind": "libraryList", "dataSource": {"path": "scripts/run-wgsextract.sh", "arguments": ["--json", "tools", "list"],
    "timeoutSeconds": 30, "transform": {"module": "transforms/tools.mjs", "export": "items"}}}],
  "actions": [{"id": "tool-install", "title": "Install", "command": {"executable": "{{bundleRoot}}/scripts/run-action.sh", "arguments": ["install"]}}]}]}`,
		"pages/extract.json": `{"id": "extract", "title": "Extract", "sections": [{"id": "variant-calling", "title": "Variant calling",
  "controls": [{"id": "vcf_callers", "kind": "checkboxMatrix", "options": [{"id": "gatk", "title": "GATK"}],
    "dataSource": {"path": "scripts/run-wgsextract.sh", "arguments": ["--json", "tools", "list"],
    "timeoutSeconds": 30, "transform": {"module": "transforms/tools.mjs", "export": "toolStatus"}}}]}]}`,
		"tools-list.json": classicToolsListFixture,
		"scripts/run-wgsextract.sh": `#!/bin/sh
dir=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
echo run >> "$dir/runs.log"
sleep 0.3
cat "$dir/tools-list.json"
`,
		"scripts/run-action.sh": "#!/bin/sh\necho installed\n",
	}
	for name, content := range files {
		mode := os.FileMode(0o644)
		if strings.HasSuffix(name, ".sh") {
			mode = 0o755
		}
		if err := os.WriteFile(filepath.Join(bundleDir, name), []byte(content), mode); err != nil {
			t.Fatal(err)
		}
	}
	return bundleDir
}

func classicToolsListRuns(t *testing.T, bundleDir string) int {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(bundleDir, "runs.log"))
	if os.IsNotExist(err) {
		return 0
	}
	if err != nil {
		t.Fatal(err)
	}
	return strings.Count(string(data), "run\n")
}

func classicToolsListTestServer(t *testing.T, bundleDir string) (string, func(string, any) (int, []byte, error)) {
	t.Helper()
	wsDir := t.TempDir()
	cfgPath := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("output_directory = \"\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	token := strings.Repeat("c", 32)
	srv, err := server.New(server.Config{
		APIToken:            token,
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		ConfigFilePath:      cfgPath,
		AppSettingsFilePath: filepath.Join(t.TempDir(), "settings.json"),
		AppSupportDir:       t.TempDir(),
		AppVersion:          "0.99.0-test",
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	post := func(path string, body any) (int, []byte, error) {
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(req)
		if err != nil {
			return 0, nil, err
		}
		defer resp.Body.Close()
		data, err := io.ReadAll(resp.Body)
		return resp.StatusCode, data, err
	}
	return cfgPath, post
}

// TestClassicToolsListDataSourcesShareOneCachedRun covers #2914: the Classic Tools table and
// the variant-caller matrix share one `tools list` run, whose output each transforms exactly
// as before, and a refresh, a config change or an action run makes the next load run again.
func TestClassicToolsListDataSourcesShareOneCachedRun(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("shell script fixture test runs on Unix")
	}
	bundleDir := writeClassicToolsListBundle(t)
	cfgPath, post := classicToolsListTestServer(t, bundleDir)
	tableSource := map[string]any{"pageID": "tools", "sectionID": "tool-management", "controlID": "tools"}
	matrixSource := map[string]any{"pageID": "extract", "sectionID": "variant-calling", "controlID": "vcf_callers"}
	load := func(source map[string]any, refresh bool) ([]byte, error) {
		body := map[string]any{"source": source}
		if refresh {
			body["refresh"] = true
		}
		status, data, err := post("/api/datasource", body)
		if err != nil {
			return nil, err
		}
		if status != http.StatusOK {
			return nil, fmt.Errorf("datasource %v: status %d body %s", source["controlID"], status, data)
		}
		return data, nil
	}
	mustLoad := func(source map[string]any, refresh bool) {
		t.Helper()
		if _, err := load(source, refresh); err != nil {
			t.Fatal(err)
		}
	}
	want := func(export string) []byte {
		t.Helper()
		payload, err := classic.ApplyTransform("scripts/run-wgsextract.sh", "transforms/tools.mjs", export, []byte(classicToolsListFixture))
		if err != nil {
			t.Fatal(err)
		}
		var out bytes.Buffer
		if err := json.NewEncoder(&out).Encode(payload); err != nil {
			t.Fatal(err)
		}
		return out.Bytes()
	}

	// The table and the matrix load at once, as on a Classic page that shows both.
	var wg sync.WaitGroup
	var table, matrix []byte
	var tableErr, matrixErr error
	wg.Add(2)
	go func() { defer wg.Done(); table, tableErr = load(tableSource, false) }()
	go func() { defer wg.Done(); matrix, matrixErr = load(matrixSource, false) }()
	wg.Wait()
	if tableErr != nil || matrixErr != nil {
		t.Fatalf("concurrent loads: table=%v matrix=%v", tableErr, matrixErr)
	}
	if runs := classicToolsListRuns(t, bundleDir); runs != 1 {
		t.Fatalf("table and matrix ran tools list %d times, want 1", runs)
	}
	if !bytes.Equal(table, want("items")) {
		t.Fatalf("Tools table payload differs from the transform of tools list:\n got %s\nwant %s", table, want("items"))
	}
	if !bytes.Equal(matrix, want("toolStatus")) {
		t.Fatalf("matrix payload differs from the transform of tools list:\n got %s\nwant %s", matrix, want("toolStatus"))
	}
	// The CLI's own statuses reach the matrix: an installed tool whose version probe failed
	// stays installed, and a name the New UI inventory drops is kept.
	var statusDoc struct {
		Tools map[string]map[string]any `json:"tools"`
	}
	if err := json.Unmarshal(matrix, &statusDoc); err != nil {
		t.Fatal(err)
	}
	if statusDoc.Tools["freebayes"]["status"] != "installed" || statusDoc.Tools["bad/name!"] == nil {
		t.Fatalf("matrix statuses differ from tools list: %v", statusDoc.Tools)
	}

	// Loading again (another page visit, a UI switch back) reuses the output.
	mustLoad(tableSource, false)
	mustLoad(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 1 {
		t.Fatalf("repeat loads ran tools list again: %d runs", runs)
	}

	// An explicit refresh runs it again, and the others then reuse that output.
	mustLoad(tableSource, true)
	mustLoad(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 2 {
		t.Fatalf("refresh: %d runs, want 2", runs)
	}

	// A config change can move the tools: the next load runs again.
	if err := os.WriteFile(cfgPath, []byte("output_directory = \"/elsewhere\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	mustLoad(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 3 {
		t.Fatalf("after a config change: %d runs, want 3", runs)
	}

	// An action run (such as a tool install) makes the next load run again.
	status, data, err := post("/api/run/stream", map[string]any{
		"action": map[string]any{"pageID": "tools", "sectionID": "tool-management", "actionID": "tool-install"},
		"runID":  "install-1",
	})
	if err != nil {
		t.Fatal(err)
	}
	if status != http.StatusOK || !strings.Contains(string(data), "complete") {
		t.Fatalf("run stream: status %d body %s", status, data)
	}
	mustLoad(tableSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 4 {
		t.Fatalf("after an action run: %d runs, want 4", runs)
	}
}

func TestClassicToolsListConfigOverrideChangesCacheKey(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell script fixture test runs on Unix")
	}
	for _, base := range []string{"bundle", "home", "app"} {
		t.Run(base, func(t *testing.T) {
			bundleDir := writeClassicToolsListBundle(t)
			configDir, override := bundleDir, "custom.toml"
			switch base {
			case "home":
				configDir, override = t.TempDir(), "~/custom.toml"
				t.Setenv("HOME", configDir)
			case "app":
				configDir = t.TempDir()
				t.Setenv("WGSEXTRACT_APP_DIR", configDir)
			}
			t.Setenv("WGSEXTRACT_GUI_CONFIG_PATH", override)
			path := filepath.Join(configDir, "custom.toml")
			_, post := classicToolsListTestServer(t, bundleDir)
			body := map[string]any{"source": map[string]any{"pageID": "tools", "sectionID": "tool-management", "controlID": "tools"}}
			for i, content := range []string{"# original", "# changed config"} {
				if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
					t.Fatal(err)
				}
				for range 2 {
					status, data, err := post("/api/datasource", body)
					if err != nil || status != http.StatusOK {
						t.Fatalf("status %d, body %s, err %v", status, data, err)
					}
				}
				if runs := classicToolsListRuns(t, bundleDir); runs != i+1 {
					t.Fatalf("config revision %d: got %d runs, want %d", i, runs, i+1)
				}
			}
		})
	}
}
