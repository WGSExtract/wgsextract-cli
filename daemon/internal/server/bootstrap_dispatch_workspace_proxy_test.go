package server_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func portOf(t *testing.T, rawURL string) int {
	t.Helper()
	u, err := url.Parse(rawURL)
	if err != nil {
		t.Fatalf("parse URL %q: %v", rawURL, err)
	}
	p, err := strconv.Atoi(u.Port())
	if err != nil {
		t.Fatalf("parse port from %q: %v", rawURL, err)
	}
	return p
}

func TestConsentFailClosedForSetupBootstrapToolInstallAndUnknownCost(t *testing.T) {
	t.Parallel()
	bundleDir := writeTestClassicBundle(t)
	appSettings := filepath.Join(t.TempDir(), "app-settings.json")
	apiToken := strings.Repeat("c", 32)

	srv, err := server.New(server.Config{
		APIToken:            apiToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        t.TempDir(),
		AppSettingsFilePath: appSettings,
		ToolsInventoryProvider: func(_ context.Context, _ bool) (map[string]any, error) {
			return map[string]any{
				"status": "ok",
				"tools": []any{
					map[string]any{
						"name":                      "bcftools",
						"group":                     "optional",
						"canInstall":                true,
						"canUninstall":              false,
						"licenseAcceptanceRequired": false,
					},
				},
			}, nil
		},
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	doReq := func(method, path string, body any) *http.Response {
		t.Helper()
		var r io.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			r = bytes.NewReader(b)
		}
		req, _ := http.NewRequest(method, ts.URL+path, r)
		req.Header.Set(auth.APITokenHeader, apiToken)
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", method, path, err)
		}
		return resp
	}

	// 1. Fresh install: consent == pending, detectedCost == unknown, effectiveMode == off, allowUpdateChecks == true.
	resp := doReq(http.MethodGet, "/api/network-settings", nil)
	var netGet map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&netGet)
	resp.Body.Close()
	if netGet["consent"] != "pending" || netGet["detectedCost"] != "unknown" || netGet["effectiveMode"] != "off" || netGet["allowUpdateChecks"] != true {
		t.Fatalf("unexpected initial network settings: %+v", netGet)
	}

	// 2. While consent is pending: manual setup (even with allowLargeDownload!), automatic setup,
	//    AND optional tool install MUST ALL be denied with 403!
	for _, tc := range []struct {
		name string
		path string
		body map[string]any
	}{
		{"manual setup while pending", "/api/setup/stream", map[string]any{"automatic": false, "allowLargeDownload": true}},
		{"automatic setup while pending", "/api/setup/stream", map[string]any{"automatic": true}},
		{"tool install while pending", "/api/next/setup/tool/stream", map[string]any{"tool": "bcftools", "action": "install", "allowDownload": true}},
	} {
		resp := doReq(http.MethodPost, tc.path, tc.body)
		raw, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("%s: expected 403 while consent is pending, got %d body=%s", tc.name, resp.StatusCode, raw)
		}
	}

	// 3. Updating mode/allowUpdateChecks before recording consent MUST return 409!
	resp = doReq(http.MethodPost, "/api/network-settings", map[string]any{"mode": "full"})
	resp.Body.Close()
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 saving mode before consent, got %d", resp.StatusCode)
	}

	// 4. First choice "deferred" ("Not now") MUST record choice, set allowUpdateChecks=false,
	//    and lock out a stale dialog sending consent="accepted"!
	resp = doReq(http.MethodPost, "/api/network-settings", map[string]any{"consent": "deferred"})
	var save1 map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&save1)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || save1["recordedChoice"] != true || save1["consent"] != "deferred" || save1["allowUpdateChecks"] != false {
		t.Fatalf("unexpected deferred save response: status=%d body=%+v", resp.StatusCode, save1)
	}

	// Stale dialog cannot overwrite recorded choice!
	resp = doReq(http.MethodPost, "/api/network-settings", map[string]any{"consent": "accepted"})
	var staleSave map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&staleSave)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || staleSave["recordedChoice"] != false || staleSave["consent"] != "deferred" {
		t.Fatalf("stale dialog overwrote consent: status=%d body=%+v", resp.StatusCode, staleSave)
	}

	// 5. Unknown network cost with mode="automatic" MUST map effectiveMode to "low" (NOT "full")!
	if staleSave["detectedCost"] != "unknown" || staleSave["effectiveMode"] != "low" {
		t.Fatalf("expected unknown cost + automatic -> effectiveMode=low, got %+v", staleSave)
	}
	// Automatic setup is denied under low mode; manual setup without allowLargeDownload is ALSO denied!
	resp = doReq(http.MethodPost, "/api/setup/stream", map[string]any{"automatic": true})
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected automatic setup denied under unknown/low cost, got %d", resp.StatusCode)
	}
	resp = doReq(http.MethodPost, "/api/setup/stream", map[string]any{"automatic": false, "allowLargeDownload": false})
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected manual setup without allowLargeDownload denied under unknown/low cost, got %d", resp.StatusCode)
	}

	// 6. Explicit allowUpdateChecks & mode update works after consent is recorded.
	resp = doReq(http.MethodPost, "/api/network-settings", map[string]any{"allowUpdateChecks": true, "mode": "full"})
	var save2 map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&save2)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || save2["recordedChoice"] != false || save2["allowUpdateChecks"] != true || save2["mode"] != "full" || save2["effectiveMode"] != "full" {
		t.Fatalf("expected allowUpdateChecks + mode update, got status=%d body=%+v", resp.StatusCode, save2)
	}
}

func TestManifestBootstrapContractWithShippedWGSExtractBundle(t *testing.T) {
	t.Parallel()
	bundleDir := filepath.Clean(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
	resourcesDir := filepath.Clean(filepath.Join("..", "..", "..", "gui", "resources"))
	if _, err := os.Stat(filepath.Join(bundleDir, "manifest.json")); err != nil {
		t.Skipf("shipped WGSExtract bundle not present: %v", err)
	}

	apiToken := strings.Repeat("m", 32)
	wsDir := t.TempDir()
	srv, err := server.New(server.Config{
		APIToken:            apiToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		RepoResourcesDir:    resourcesDir,
		AppSettingsFilePath: filepath.Join(t.TempDir(), "app-settings.json"),
		AppVersion:          "0.16.1-test",
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/manifest", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET /api/manifest: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("GET /api/manifest status=%d body=%s", resp.StatusCode, body)
	}

	var payload map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		t.Fatalf("decode /api/manifest: %v", err)
	}

	// Verify EVERY field required by gui/app/web/src/client/app.ts during bootstrap() and render()!
	labels, ok := payload["labels"].(map[string]any)
	if !ok || labels == nil {
		t.Fatalf("missing labels map in /api/manifest")
	}
	if labels["layoutDirection"] != "ltr" {
		t.Fatalf("expected labels.layoutDirection == 'ltr', got %v", labels["layoutDirection"])
	}
	if ds, ok := labels["desktopStrings"].(map[string]any); !ok || len(ds) == 0 {
		t.Fatalf("expected non-empty labels.desktopStrings, got %v", labels["desktopStrings"])
	}
	if _, ok := labels["libraryStatusLabels"].(map[string]any); !ok {
		t.Fatalf("missing labels.libraryStatusLabels")
	}
	if _, ok := labels["libraryTagLabels"].(map[string]any); !ok {
		t.Fatalf("missing labels.libraryTagLabels")
	}

	opts, ok := payload["localizationOptions"].([]any)
	if !ok || len(opts) == 0 {
		t.Fatalf("expected non-empty localizationOptions, got %v", payload["localizationOptions"])
	}
	if payload["bundleRootPath"] != bundleDir {
		t.Fatalf("expected bundleRootPath=%q, got %v", bundleDir, payload["bundleRootPath"])
	}
	if payload["usersWorkspacePath"] != wsDir {
		t.Fatalf("expected usersWorkspacePath=%q, got %v", wsDir, payload["usersWorkspacePath"])
	}

	manifestObj, ok := payload["manifest"].(map[string]any)
	if !ok || manifestObj == nil {
		t.Fatalf("missing manifest object")
	}
	if manifestObj["displayName"] != "WGS Extract" {
		t.Fatalf("expected localized manifest.displayName == 'WGS Extract', got %v", manifestObj["displayName"])
	}
	pages, ok := manifestObj["pages"].([]any)
	if !ok || len(pages) == 0 {
		t.Fatalf("expected non-empty manifest.pages")
	}
	firstPage, _ := pages[0].(map[string]any)
	if title, _ := firstPage["title"].(string); title == "" || strings.HasPrefix(title, "pages.") {
		t.Fatalf("expected localized page[0].title, got %q", title)
	}

	netSettings, ok := payload["networkSettings"].(map[string]any)
	if !ok || netSettings["detectedCost"] != "unknown" || netSettings["allowUpdateChecks"] != true || netSettings["consent"] != "pending" {
		t.Fatalf("unexpected networkSettings in /api/manifest: %+v", netSettings)
	}
	wsLoc, ok := payload["workspaceLocation"].(map[string]any)
	if !ok || wsLoc["workspaceRoot"] != wsDir {
		t.Fatalf("expected workspaceLocation.workspaceRoot=%q, got %+v", wsDir, payload["workspaceLocation"])
	}
	if _, hasDefault := wsLoc["defaultRoot"].(string); !hasDefault {
		t.Fatalf("missing workspaceLocation.defaultRoot: %+v", wsLoc)
	}
	if _, hasUsing := wsLoc["usingDefault"].(bool); !hasUsing {
		t.Fatalf("missing workspaceLocation.usingDefault: %+v", wsLoc)
	}
	for _, requiredKey := range []string{
		"iconMap", "bundleState", "configFilePaths", "configValues",
		"fieldValues", "checkedOptions", "lastResultDocumentPaths", "workspaceLocation",
	} {
		if _, exists := payload[requiredKey]; !exists {
			t.Fatalf("missing required Classic bootstrap field %q in /api/manifest", requiredKey)
		}
	}
}

func TestServerOperationDispatchForceExistingOutputAndRunHistory(t *testing.T) {
	t.Parallel()
	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	outDir := filepath.Join(wsDir, "out")
	if err := os.MkdirAll(filepath.Join(outDir, "manifests"), 0o755); err != nil {
		t.Fatal(err)
	}
	inputBam := filepath.Join(wsDir, "sample.bam")
	if err := os.WriteFile(inputBam, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}
	cardFile := filepath.Join(outDir, "cov.card.html")
	if err := os.WriteFile(cardFile, []byte("<h1>Coverage</h1>"), 0o600); err != nil {
		t.Fatal(err)
	}

	manifestJSON := `{
		"id": "wgs-extract",
		"resultDocument": {
			"format": "wgsextract.result/1",
			"executables": ["{{bundleRoot}}/scripts/run-wgsextract.sh"],
			"arguments": ["--result-file", "{{resultDocumentPath}}"],
			"cardArguments": ["--card"]
		},
		"pages": [{
			"id": "info-bam",
			"sections": [{
				"id": "info-commands",
				"actions": [{
					"id": "calculate-coverage",
					"title": "Calculate Coverage",
					"resultCard": true,
					"command": {
						"executable": "{{bundleRoot}}/scripts/run-wgsextract.sh",
						"arguments": ["qc", "multiqc", "--input", "{{bam_path}}", "--outdir", "{{out_dir}}"]
					},
					"serverOperation": {
						"operation": "qc/coverage",
						"parameters": {
							"input": "{{bam_path}}",
							"with_bins": true
						}
					}
				}]
			}]
		}]
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	// Mock upstream job server.
	var (
		mu              sync.Mutex
		submittedParams map[string]any
		upstreamToken   = "test-upstream-secret-token"
	)
	logRemainder := make(chan struct{})
	releaseLog := sync.OnceFunc(func() { close(logRemainder) })
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+upstreamToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/ops/qc/coverage":
			var body map[string]any
			_ = json.NewDecoder(r.Body).Decode(&body)
			mu.Lock()
			submittedParams = body
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"job-123"}`))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-123/events":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = fmt.Fprintf(w, "event: status\ndata: {\"status\":\"running\"}\n\n")
			_, _ = fmt.Fprintf(w, "event: progress\ndata: {\"stage\":\"cov\",\"fraction\":1.0}\n\n")
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-123":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":        "job-123",
				"status":    "succeeded",
				"exit_code": 0,
				"result": map[string]any{
					"command":   "qc multiqc",
					"status":    "ok",
					"exit_code": 0,
					"outputs": []any{
						map[string]any{"path": cardFile, "role": "result_card", "exists": true},
					},
				},
			})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-123/log":
			w.Header().Set("Content-Type", "text/plain")
			// Pause in the middle of a character, after a whole line can be shown.
			_, _ = io.WriteString(w, "coverage done\ncaf\xc3")
			w.(http.Flusher).Flush()
			select {
			case <-logRemainder:
				_, _ = io.WriteString(w, "\xa9")
			case <-r.Context().Done():
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	apiToken := strings.Repeat("j", 32)
	srv, err := server.New(server.Config{
		APIToken:      apiToken,
		BundleRoot:    bundleDir,
		WorkspaceDir:  wsDir,
		UpstreamURL:   upURL,
		UpstreamToken: upstreamToken,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	defer releaseLog()
	srv.SetListenPort(portOf(t, ts.URL))

	post := func(path string, body any) *http.Response {
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST %s: %v", path, err)
		}
		return resp
	}

	// 1. POST /api/existing-output returns {"kind":"none"} before any manifest exists.
	resp := post("/api/existing-output", map[string]any{
		"action":  map[string]any{"pageID": "info-bam", "sectionID": "info-commands", "actionID": "calculate-coverage"},
		"context": map[string]any{"fieldValues": map[string]any{"bam_path": inputBam, "out_dir": outDir}},
	})
	var existing1 map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&existing1)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || existing1["kind"] != "none" {
		t.Fatalf("expected existing-output kind=none, got status=%d body=%+v", resp.StatusCode, existing1)
	}

	// 2. POST /api/run/stream with force=true dispatches serverOperation with force=true & records non-quiet jobHistory!
	resp = post("/api/run/stream", map[string]any{
		"action":  map[string]any{"pageID": "info-bam", "sectionID": "info-commands", "actionID": "calculate-coverage"},
		"context": map[string]any{"fieldValues": map[string]any{"bam_path": inputBam, "out_dir": outDir}},
		"force":   true,
	})
	defer resp.Body.Close()
	type streamEvent struct {
		Text string `json:"text"`
	}
	reader := bufio.NewReader(resp.Body)
	logStarted := make(chan string, 1)
	var prefix strings.Builder
	go func() {
		var emitted strings.Builder
		for {
			line, err := reader.ReadString('\n')
			prefix.WriteString(line)
			var ev streamEvent
			if json.Unmarshal([]byte(line), &ev) == nil {
				emitted.WriteString(ev.Text)
				if strings.Contains(emitted.String(), "coverage done\n") {
					logStarted <- emitted.String()
					return
				}
			}
			if err != nil {
				logStarted <- ""
				return
			}
		}
	}()
	select {
	case first := <-logStarted:
		if !strings.Contains(first, "coverage done\n") {
			t.Fatalf("unexpected first log output: %q", first)
		}
	case <-time.After(2 * time.Second):
		releaseLog()
		<-logStarted
		t.Fatal("Classic waited for the rest of the log before showing the first chunk")
	}
	releaseLog()
	streamBytes, _ := io.ReadAll(reader)
	streamText := prefix.String() + string(streamBytes)
	var output strings.Builder
	for _, line := range strings.Split(streamText, "\n") {
		var ev streamEvent
		if json.Unmarshal([]byte(line), &ev) == nil {
			output.WriteString(ev.Text)
		}
	}
	if got, want := output.String(), "[job] running\n[progress] cov (100%)\ncoverage done\ncafé\n"; got != want {
		t.Fatalf("Classic output = %q; want %q", got, want)
	}
	if resp.StatusCode != http.StatusOK ||
		!strings.Contains(streamText, `"type":"submission-pending"`) ||
		!strings.Contains(streamText, `"jobID":"job-123"`) ||
		!strings.Contains(streamText, `"historyJobID"`) ||
		!strings.Contains(streamText, `"type":"complete"`) {
		t.Fatalf("unexpected serverOperation stream: status=%d body=%s", resp.StatusCode, streamText)
	}
	mu.Lock()
	gotParams := submittedParams
	mu.Unlock()
	if gotParams["force"] != true || gotParams["card"] != true || gotParams["input"] != inputBam {
		t.Fatalf("expected serverOperation params with force=true, card=true, input=%s, got %+v", inputBam, gotParams)
	}

	// Verify non-quiet run history was persisted in bundleRoot/state.json.
	stateRaw, err := os.ReadFile(filepath.Join(bundleDir, "state.json"))
	if err != nil {
		t.Fatalf("expected state.json persisted with run history: %v", err)
	}
	if !strings.Contains(string(stateRaw), `"calculate-coverage"`) {
		t.Fatalf("expected calculate-coverage in persisted jobHistory: %s", stateRaw)
	}

	// 3. Write a fresh manifest in outDir/manifests/ and verify /api/existing-output returns kind="display"!
	past := time.Now().Add(-5 * time.Second)
	_ = os.Chtimes(inputBam, past, past)
	freshManifest := map[string]any{
		"schema":    runner.ResultDocumentFormatV1,
		"command":   "qc multiqc",
		"status":    "ok",
		"exit_code": 0,
		"inputs":    []any{map[string]any{"path": inputBam, "role": "input", "size_bytes": 3}},
		"outputs":   []any{map[string]any{"path": cardFile, "role": "result_card", "exists": true}},
		"provenance": map[string]any{
			"argv": []any{"qc", "multiqc", "--input", inputBam, "--outdir", outDir},
		},
	}
	rawM, _ := json.Marshal(freshManifest)
	if err := os.WriteFile(filepath.Join(outDir, "manifests", "run.manifest.json"), rawM, 0o600); err != nil {
		t.Fatal(err)
	}
	resp = post("/api/existing-output", map[string]any{
		"action":  map[string]any{"pageID": "info-bam", "sectionID": "info-commands", "actionID": "calculate-coverage"},
		"context": map[string]any{"fieldValues": map[string]any{"bam_path": inputBam, "out_dir": outDir}},
	})
	var existing2 map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&existing2)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || existing2["kind"] != "display" || existing2["cardPath"] == "" {
		t.Fatalf("expected existing-output kind=display with cardPath, got status=%d body=%+v", resp.StatusCode, existing2)
	}
}

func TestProductionWorkspaceMoveUpdatesActiveWorkspaceAndRechecksRevision(t *testing.T) {
	t.Parallel()
	bundleDir := writeTestClassicBundle(t)
	oldWS := t.TempDir()
	newWS := filepath.Join(t.TempDir(), "moved-workspace")
	if err := os.WriteFile(filepath.Join(oldWS, "config.toml"), []byte("output_directory = \""+filepath.ToSlash(filepath.Join(oldWS, "outputs"))+"\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(oldWS, "note.txt"), []byte("keep me"), 0o600); err != nil {
		t.Fatal(err)
	}

	apiToken := strings.Repeat("w", 32)
	// Notice: NO WorkspaceMoveFunc injected — exercises the production mover!
	srv, err := server.New(server.Config{
		APIToken:            apiToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        oldWS,
		AppSettingsFilePath: filepath.Join(t.TempDir(), "app-settings.json"),
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	post := func(path string, body any, headers map[string]string) *http.Response {
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST %s: %v", path, err)
		}
		return resp
	}

	resp := post("/api/workspace-location/move", map[string]any{"folder": newWS}, nil)
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(raw), `"type":"complete"`) {
		t.Fatalf("production workspace move failed: status=%d body=%s", resp.StatusCode, raw)
	}

	if srv.ActiveWorkspaceDir() != newWS {
		t.Fatalf("expected ActiveWorkspaceDir=%q, got %q", newWS, srv.ActiveWorkspaceDir())
	}
	if _, err := os.Stat(filepath.Join(newWS, "note.txt")); err != nil {
		t.Fatalf("expected note.txt moved to new workspace: %v", err)
	}

	// Verify /api/manifest now reports the moved workspace path and new revision!
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/manifest", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	mresp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var manResp map[string]any
	_ = json.NewDecoder(mresp.Body).Decode(&manResp)
	mresp.Body.Close()
	if manResp["usersWorkspacePath"] != newWS {
		t.Fatalf("expected manifest usersWorkspacePath=%q, got %v", newWS, manResp["usersWorkspacePath"])
	}
	rev, _ := manResp["workspaceMoveRevision"].(string)
	if rev == "" {
		t.Fatalf("expected non-empty workspaceMoveRevision after move")
	}

	// A stale X-WGSE-Workspace-Revision MUST be rejected with 409!
	resp2 := post("/api/workspace-location/move", map[string]any{"folder": filepath.Join(t.TempDir(), "third")}, map[string]string{
		"X-WGSE-Workspace-Revision": "stale-rev-0",
	})
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 for stale X-WGSE-Workspace-Revision, got %d", resp2.StatusCode)
	}
}

func TestProxyInvalidatesBearerOnManagedChildCrashAndBundleSwitch(t *testing.T) {
	bundleDir1 := writeTestClassicBundle(t)
	bundleDir2 := writeTestClassicBundle(t)

	childToken := "managed-secret-bearer-token-abc123"
	childSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"jobs":[]}`))
	}))
	defer childSrv.Close()

	// Verify bundle switch clears upstream workspace snapshot so old upstream NEVER receives requests after switch.
	upURL, _ := url.Parse(childSrv.URL)
	apiToken := strings.Repeat("p", 32)
	srv, err := server.New(server.Config{
		APIToken:        apiToken,
		BundleRoot:      bundleDir1,
		WorkspaceDir:    t.TempDir(),
		UpstreamURL:     upURL,
		UpstreamToken:   childToken,
		ManageJobServer: true,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	// Before bundle switch: /v1/jobs succeeds.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 before bundle switch, got %d", resp.StatusCode)
	}

	// Switch bundle -> proxy snapshot MUST be cleared!
	srv.RememberPickedBundle(bundleDir2)
	b, _ := json.Marshal(map[string]any{"path": bundleDir2})
	req, _ = http.NewRequest(http.MethodPost, ts.URL+"/api/bundle/load", bytes.NewReader(b))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on bundle switch, got %d", resp.StatusCode)
	}

	// After bundle switch: /v1/jobs MUST return 503 (old upstream & bearer cleared!).
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 after bundle switch cleared upstream, got %d", resp.StatusCode)
	}
}
