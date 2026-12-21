package server_test

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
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

// TestClassicToolsListDataSourcesShareOneCachedRun covers #2914: the Classic Tools table and
// the variant-caller matrix share one `tools list` run, whose output each transforms exactly
// as before, and a refresh, a config change or an action run makes the next load run again.
func TestClassicToolsListDataSourcesShareOneCachedRun(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("shell script fixture test runs on Unix")
	}
	bundleDir := writeClassicToolsListBundle(t)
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
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	post := func(path string, body any) (int, []byte) {
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(req)
		if err != nil {
			t.Errorf("POST %s: %v", path, err)
			return 0, nil
		}
		defer resp.Body.Close()
		data, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, data
	}
	tableSource := map[string]any{"pageID": "tools", "sectionID": "tool-management", "controlID": "tools"}
	matrixSource := map[string]any{"pageID": "extract", "sectionID": "variant-calling", "controlID": "vcf_callers"}
	load := func(source map[string]any, refresh bool) any {
		t.Helper()
		body := map[string]any{"source": source}
		if refresh {
			body["refresh"] = true
		}
		status, data := post("/api/datasource", body)
		if status != http.StatusOK {
			t.Fatalf("datasource %v: status %d body %s", source["controlID"], status, data)
		}
		var payload any
		if err := json.Unmarshal(data, &payload); err != nil {
			t.Fatal(err)
		}
		return payload
	}
	want := func(export string) any {
		t.Helper()
		payload, err := classic.ApplyTransform("scripts/run-wgsextract.sh", "transforms/tools.mjs", export, []byte(classicToolsListFixture))
		if err != nil {
			t.Fatal(err)
		}
		encoded, _ := json.Marshal(payload)
		var out any
		_ = json.Unmarshal(encoded, &out)
		return out
	}

	// The table and the matrix load at once, as on a Classic page that shows both.
	var wg sync.WaitGroup
	var table, matrix any
	wg.Add(2)
	go func() { defer wg.Done(); table = load(tableSource, false) }()
	go func() { defer wg.Done(); matrix = load(matrixSource, false) }()
	wg.Wait()
	if t.Failed() {
		t.FailNow()
	}
	if runs := classicToolsListRuns(t, bundleDir); runs != 1 {
		t.Fatalf("table and matrix ran tools list %d times, want 1", runs)
	}
	if !reflect.DeepEqual(table, want("items")) {
		t.Fatalf("Tools table payload differs from the transform of tools list:\n got %v\nwant %v", table, want("items"))
	}
	if !reflect.DeepEqual(matrix, want("toolStatus")) {
		t.Fatalf("matrix payload differs from the transform of tools list:\n got %v\nwant %v", matrix, want("toolStatus"))
	}
	// The CLI's own statuses reach the matrix: an installed tool whose version probe failed
	// stays installed, and a name the New UI inventory drops is kept.
	tools := matrix.(map[string]any)["tools"].(map[string]any)
	if tools["freebayes"].(map[string]any)["status"] != "installed" || tools["bad/name!"] == nil {
		t.Fatalf("matrix statuses differ from tools list: %v", tools)
	}

	// Loading again (another page visit, a UI switch back) reuses the output.
	load(tableSource, false)
	load(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 1 {
		t.Fatalf("repeat loads ran tools list again: %d runs", runs)
	}

	// An explicit refresh runs it again, and the others then reuse that output.
	load(tableSource, true)
	load(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 2 {
		t.Fatalf("refresh: %d runs, want 2", runs)
	}

	// A config change can move the tools: the next load runs again.
	if err := os.WriteFile(cfgPath, []byte("output_directory = \"/elsewhere\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	load(matrixSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 3 {
		t.Fatalf("after a config change: %d runs, want 3", runs)
	}

	// An action run (such as a tool install) makes the next load run again.
	status, data := post("/api/run/stream", map[string]any{
		"action": map[string]any{"pageID": "tools", "sectionID": "tool-management", "actionID": "tool-install"},
		"runID":  "install-1",
	})
	if status != http.StatusOK || !strings.Contains(string(data), "complete") {
		t.Fatalf("run stream: status %d body %s", status, data)
	}
	load(tableSource, false)
	if runs := classicToolsListRuns(t, bundleDir); runs != 4 {
		t.Fatalf("after an action run: %d runs, want 4", runs)
	}
}
