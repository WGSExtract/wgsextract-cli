//go:build !windows

package server_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func TestLocaleAndStateSymlinkRefusedAndCorruptStatePreserved(t *testing.T) {
	t.Parallel()
	outside := t.TempDir()
	outsideState := filepath.Join(outside, "victim.txt")
	if err := os.WriteFile(outsideState, []byte("DO NOT OVERWRITE"), 0o600); err != nil {
		t.Fatal(err)
	}
	outsideLocale := filepath.Join(outside, "strings.fr.toml")
	if err := os.WriteFile(outsideLocale, []byte("\"language.name\" = \"EscapedFrench\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	bundleDir := writeTestClassicBundle(t)
	if err := os.Symlink(outsideLocale, filepath.Join(bundleDir, "strings", "strings.fr.toml")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideState, filepath.Join(bundleDir, "state.json")); err != nil {
		t.Fatal(err)
	}

	apiToken := strings.Repeat("s", 32)
	srv, err := server.New(server.Config{
		APIToken:     apiToken,
		BundleRoot:   bundleDir,
		WorkspaceDir: t.TempDir(),
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	// 1. Symlinked locale file escaping bundle root MUST NOT be loaded.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/locales", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	locBody, readErr := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || readErr != nil {
		t.Fatalf("locale listing failed: status=%d err=%v", resp.StatusCode, readErr)
	}
	var locales struct {
		Options []struct {
			Code string `json:"code"`
		} `json:"options"`
	}
	if err := json.Unmarshal(locBody, &locales); err != nil {
		t.Fatal(err)
	}
	foundEnglish := false
	for _, option := range locales.Options {
		if option.Code == "en" {
			foundEnglish = true
		}
	}
	if !foundEnglish {
		t.Fatalf("missing bundled English locale: %s", locBody)
	}
	if strings.Contains(string(locBody), "EscapedFrench") {
		t.Fatalf("symlinked locale file escaped bundle root: %s", locBody)
	}

	// 2. POST /api/state/save MUST refuse symlinked state.json and leave victim.txt untouched!
	b, _ := json.Marshal(map[string]any{"bundleGeneration": 0, "state": map[string]any{"uiMode": "advanced"}})
	req, _ = http.NewRequest(http.MethodPost, ts.URL+"/api/state/save", bytes.NewReader(b))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for symlinked state.json, got %d", resp.StatusCode)
	}
	victimAfter, _ := os.ReadFile(outsideState)
	if string(victimAfter) != "DO NOT OVERWRITE" {
		t.Fatalf("symlinked state.json overwrote outside target: %q", victimAfter)
	}

	// 3. Replace symlink with a malformed regular state.json -> save preserves original as .corrupt-*
	//    and GET /api/manifest surfaces stateWarning!
	_ = os.Remove(filepath.Join(bundleDir, "state.json"))
	corruptContent := `{"broken_json": `
	if err := os.WriteFile(filepath.Join(bundleDir, "state.json"), []byte(corruptContent), 0o600); err != nil {
		t.Fatal(err)
	}

	req, _ = http.NewRequest(http.MethodPost, ts.URL+"/api/state/save", bytes.NewReader(b))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 after preserving corrupt state.json, got %d", resp.StatusCode)
	}

	matches, _ := filepath.Glob(filepath.Join(bundleDir, "state.json.corrupt-*"))
	if len(matches) != 1 {
		t.Fatalf("expected exactly 1 preserved corrupt state backup, got %v", matches)
	}
	preserved, _ := os.ReadFile(matches[0])
	if string(preserved) != corruptContent {
		t.Fatalf("preserved corrupt backup content mismatch: got %q, want %q", preserved, corruptContent)
	}

	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/manifest", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var man map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&man)
	resp.Body.Close()
	if warn, _ := man["stateWarning"].(string); !strings.Contains(warn, "state.json.corrupt-") {
		t.Fatalf("expected stateWarning referencing backup in /api/manifest, got %v", man["stateWarning"])
	}
}

func TestConfigExtensionGuardCanonicalAndExtensionless(t *testing.T) {
	t.Parallel()
	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	manifestJSON := `{
		"id": "cfg-test",
		"pages": [{
			"id": "settings",
			"sections": [{
				"id": "s1",
				"controls": [
					{
						"id": "toml_editor",
						"kind": "configEditor",
						"configFile": {"path": "{{usersWorkspace}}/config.toml"},
						"settings": [{"id": "out", "key": "output_directory", "kind": "text"}]
					},
					{
						"id": "extless_editor",
						"kind": "configEditor",
						"configFile": {"path": "{{usersWorkspace}}/plainconfig"},
						"settings": [{"id": "out", "key": "output_directory", "kind": "text"}]
					}
				]
			}]
		}]
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	// Create a symlink named evil.toml -> target.sh (non-.toml canonical target!).
	victim := filepath.Join(wsDir, "target.sh")
	if err := os.WriteFile(victim, []byte("#!/bin/sh\necho untouched\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	evilLink := filepath.Join(wsDir, "evil.toml")
	if err := os.Symlink(victim, evilLink); err != nil {
		t.Fatal(err)
	}

	apiToken := strings.Repeat("e", 32)
	srv, err := server.New(server.Config{
		APIToken:     apiToken,
		BundleRoot:   bundleDir,
		WorkspaceDir: wsDir,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	post := func(path string, body any) int {
		b, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, ts.URL+path, bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST %s: %v", path, err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}

	// 1. Extensionless declaration MUST reject ANY override path.
	if st := post("/api/config/save", map[string]any{
		"controlID": "extless_editor",
		"path":      filepath.Join(wsDir, "otherfile"),
		"values":    map[string]any{"output_directory": "/tmp/x"},
	}); st != http.StatusForbidden {
		t.Fatalf("expected 403 for override on extensionless config declaration, got %d", st)
	}

	// 2. Symlink evil.toml -> target.sh MUST be rejected on BOTH load and save, leaving target.sh intact!
	if st := post("/api/config/load", map[string]any{
		"controlID": "toml_editor",
		"path":      evilLink,
	}); st != http.StatusForbidden {
		t.Fatalf("expected 403 for symlinked .toml -> .sh on /api/config/load, got %d", st)
	}
	if st := post("/api/config/save", map[string]any{
		"controlID": "toml_editor",
		"path":      evilLink,
		"values":    map[string]any{"output_directory": "/tmp/pwn"},
	}); st != http.StatusForbidden {
		t.Fatalf("expected 403 for symlinked .toml -> .sh on /api/config/save, got %d", st)
	}
	after, _ := os.ReadFile(victim)
	if string(after) != "#!/bin/sh\necho untouched\n" {
		t.Fatalf("target.sh was modified through evil.toml symlink: %q", after)
	}
}

func TestResultCardEnforcesSuffixRegularAndSizeCap(t *testing.T) {
	t.Parallel()
	bundleDir := writeTestClassicBundle(t)
	outDir := t.TempDir()

	bamFile := filepath.Join(outDir, "sample.bam")
	plainHTML := filepath.Join(outDir, "card.html")
	okCard := filepath.Join(outDir, "ok.card.html")
	hugeCard := filepath.Join(outDir, "huge.card.html")
	fifoCard := filepath.Join(outDir, "pipe.card.html")

	_ = os.WriteFile(bamFile, []byte("BAM"), 0o600)
	_ = os.WriteFile(plainHTML, []byte("<p>not a card suffix</p>"), 0o600)
	_ = os.WriteFile(okCard, []byte("<h1>OK Card</h1>"), 0o600)
	// 9 MiB sparse/zero file exceeding 8 MiB limit.
	f, err := os.Create(hugeCard)
	if err != nil {
		t.Fatal(err)
	}
	if err := f.Truncate(9 << 20); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()
	if err := syscall.Mkfifo(fifoCard, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}

	apiToken := strings.Repeat("r", 32)
	srv, err := server.New(server.Config{
		APIToken:     apiToken,
		BundleRoot:   bundleDir,
		WorkspaceDir: t.TempDir(),
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	// Authorize ALL five paths as remembered action outputs.
	srv.RememberResultPaths(outDir, bamFile, plainHTML, okCard, hugeCard, fifoCard)

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	postCard := func(p string) (int, map[string]any) {
		b, _ := json.Marshal(map[string]any{"path": p})
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/result/card", bytes.NewReader(b))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST /api/result/card %s: %v", p, err)
		}
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		resp.Body.Close()
		return resp.StatusCode, out
	}

	if st, _ := postCard(bamFile); st != http.StatusForbidden {
		t.Fatalf("expected 403 for remembered non-.card.html BAM, got %d", st)
	}
	if st, _ := postCard(plainHTML); st != http.StatusForbidden {
		t.Fatalf("expected 403 for remembered card.html without .card.html suffix, got %d", st)
	}
	if st, _ := postCard(hugeCard); st != http.StatusRequestEntityTooLarge {
		t.Fatalf("expected 413 for oversized 9 MiB .card.html, got %d", st)
	}

	// FIFO card MUST return 404 promptly without blocking!
	fifoDone := make(chan int, 1)
	go func() {
		st, _ := postCard(fifoCard)
		fifoDone <- st
	}()
	select {
	case st := <-fifoDone:
		if st != http.StatusNotFound {
			t.Fatalf("expected 404 for FIFO .card.html, got %d", st)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("/api/result/card hung on FIFO .card.html")
	}

	if st, out := postCard(okCard); st != http.StatusOK || out["name"] != "ok.card.html" || out["html"] != "<h1>OK Card</h1>" {
		t.Fatalf("expected 200 with name+html for valid .card.html, got status=%d out=%+v", st, out)
	}
}

func TestSlowStreamReaderDoesNotBlockStopCancellation(t *testing.T) {
	t.Parallel()
	bundleDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	// Flood stdout continuously so TCP send buffer fills when client stops reading.
	floodScript := filepath.Join(scriptsDir, "flood.sh")
	if err := os.WriteFile(floodScript, []byte("#!/bin/sh\nwhile true; do printf '%04096d\\n' 1; done\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	manifestJSON := `{
		"id": "flood-test",
		"pages": [{
			"id": "p1",
			"sections": [{
				"id": "s1",
				"actions": [{
					"id": "flood",
					"quiet": true,
					"command": {"executable": "{{bundleRoot}}/scripts/flood.sh", "arguments": []}
				}]
			}]
		}]
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})
	apiToken := strings.Repeat("f", 32)
	srv, err := server.New(server.Config{
		APIToken:           apiToken,
		BundleRoot:         bundleDir,
		WorkspaceDir:       t.TempDir(),
		ProcessManager:     pm,
		StreamWriteTimeout: 150 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	// Connect with raw TCP so we can read only the HTTP headers and then STOP reading while staying connected!
	conn, err := net.Dial("tcp", strings.TrimPrefix(ts.URL, "http://"))
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()

	reqBody := `{"action":{"pageID":"p1","sectionID":"s1","actionID":"flood"},"runID":"slow-run-1"}`
	rawReq := fmt.Sprintf("POST /api/run/stream HTTP/1.1\r\nHost: %s\r\nX-GFC-Token: %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s",
		strings.TrimPrefix(ts.URL, "http://"), apiToken, len(reqBody), reqBody)
	if _, err := conn.Write([]byte(rawReq)); err != nil {
		t.Fatal(err)
	}

	_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	response, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatalf("read stream response: %v", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		t.Fatalf("stream status=%d", response.StatusCode)
	}
	// Observe actual child output before deliberately ceasing to read the stream.
	decoder := json.NewDecoder(response.Body)
	for {
		var event map[string]any
		if err := decoder.Decode(&event); err != nil {
			t.Fatalf("child produced no output: %v", err)
		}
		if event["type"] == "output" {
			break
		}
		if event["type"] == "complete" {
			t.Fatalf("child ended before output: %v", event)
		}
	}
	if pm.ActiveCount() == 0 {
		t.Fatal("flood child is not active")
	}

	// Let child run & fill socket buffer.
	time.Sleep(150 * time.Millisecond)

	// Now invoke POST /api/run/stop -> cancellation MUST complete promptly even though client is not reading!
	stopReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/run/stop", strings.NewReader(`{"runID":"slow-run-1"}`))
	stopReq.Header.Set(auth.APITokenHeader, apiToken)
	stopReq.Header.Set("Content-Type", "application/json")
	stopResp, err := http.DefaultClient.Do(stopReq)
	if err != nil {
		t.Fatalf("POST /api/run/stop: %v", err)
	}
	stopResp.Body.Close()
	if stopResp.StatusCode != http.StatusOK {
		t.Fatalf("stop status=%d", stopResp.StatusCode)
	}

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if pm.ActiveCount() == 0 {
			return
		}
		time.Sleep(2 * time.Millisecond)
	}
	t.Fatalf("slow stream reader prevented stop cancellation from completing (ActiveCount=%d)", pm.ActiveCount())
}

func TestManagedChildExitInvalidatesProxyBearerImmediately(t *testing.T) {
	t.Parallel()
	bundleDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	// Fake backend HTTP server whose port we pass to the managed child script, then we let
	// the managed child exit while the fake server stays listening on that exact port!
	var requestsAfterExit atomic.Int32
	var exited atomic.Bool
	fakeBackend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if exited.Load() {
			requestsAfterExit.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"jobs":[]}`))
	}))
	defer fakeBackend.Close()

	exitTrigger := filepath.Join(bundleDir, "die-now")
	script := filepath.Join(scriptsDir, "fake-jobserver.sh")
	body := fmt.Sprintf("#!/bin/sh\nprintf '{\"url\":\"%s/v1\",\"token\":\"dead-child-bearer-secret\"}\\n'\nwhile [ ! -f %q ]; do sleep 0.02; done\nexit 1\n",
		fakeBackend.URL, exitTrigger)
	if err := os.WriteFile(script, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(`{"id":"m","pages":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}

	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})
	mgr := jobserver.NewManager(jobserver.Options{
		Spec: jobserver.Spec{
			Command:        runner.CommandSpec{Executable: "{{bundleRoot}}/scripts/fake-jobserver.sh"},
			StartupTimeout: 5 * time.Second,
		},
		BundleRoot:     bundleDir,
		ProcessManager: pm,
	})
	defer mgr.Close(context.Background())

	if _, err := mgr.EnsureStarted(context.Background()); err != nil {
		t.Fatalf("EnsureStarted: %v", err)
	}

	apiToken := strings.Repeat("x", 32)
	srv, err := server.New(server.Config{
		APIToken:         apiToken,
		BundleRoot:       bundleDir,
		WorkspaceDir:     t.TempDir(),
		ProcessManager:   pm,
		JobServerManager: mgr,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	// Sanity check: /v1/jobs succeeds while child is alive.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 before crash, got %d", resp.StatusCode)
	}

	// Trigger managed child crash (while fakeBackend still listens on the SAME port, simulating port reuse!).
	if err := os.WriteFile(exitTrigger, []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) && mgr.ActiveAddress() != nil {
		time.Sleep(2 * time.Millisecond)
	}
	// Allow OnExit callback to finish.
	time.Sleep(50 * time.Millisecond)
	exited.Store(true)

	// Proxy MUST return 503 and NEVER send the dead child's bearer token to the same port!
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 after managed child exited, got %d", resp.StatusCode)
	}
	if got := requestsAfterExit.Load(); got != 0 {
		t.Fatalf("SECURITY REGRESSION: proxy sent %d request(s) with dead bearer token to reused port after child exit!", got)
	}
}

func TestBundleSwitchDrainsAdmittedRunsAtomically(t *testing.T) {
	t.Parallel()
	bundle1 := writeTestClassicBundle(t)
	bundle2 := writeTestClassicBundle(t)

	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})
	apiToken := strings.Repeat("b", 32)
	srv, err := server.New(server.Config{
		APIToken:       apiToken,
		BundleRoot:     bundle1,
		WorkspaceDir:   t.TempDir(),
		ProcessManager: pm,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(portOf(t, ts.URL))

	// Start a slow action on bundle1 (gen=0).
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		body := `{"action":{"pageID":"tools","sectionID":"tool-management","actionID":"slow-run"},"runID":"switch-test-1"}`
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/run/stream", strings.NewReader(body))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-WGSE-Bundle-Generation", "0")
		resp, err := http.DefaultClient.Do(req)
		if err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
		}
	}()

	// Wait until slow-run is active.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && pm.ActiveCount() == 0 {
		time.Sleep(2 * time.Millisecond)
	}
	if pm.ActiveCount() == 0 {
		t.Fatal("timed out waiting for slow-run to become active before bundle switch")
	}

	// Switch to bundle2 -> MUST revoke & drain slow-run before returning 200!
	srv.RememberPickedBundle(bundle2)
	b, _ := json.Marshal(map[string]any{"path": bundle2})
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/bundle/load", bytes.NewReader(b))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on bundle switch, got %d", resp.StatusCode)
	}
	if pm.ActiveCount() != 0 {
		t.Fatalf("expected all old bundle processes drained before bundle/load returned, got ActiveCount=%d", pm.ActiveCount())
	}

	// Stale generation 0 request MUST now be rejected with 412!
	staleReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/run/stream",
		strings.NewReader(`{"action":{"pageID":"tools","sectionID":"tool-management","actionID":"quick-run"}}`))
	staleReq.Header.Set(auth.APITokenHeader, apiToken)
	staleReq.Header.Set("Content-Type", "application/json")
	staleReq.Header.Set("X-WGSE-Bundle-Generation", "0")
	staleResp, err := http.DefaultClient.Do(staleReq)
	if err != nil {
		t.Fatal(err)
	}
	staleResp.Body.Close()
	if staleResp.StatusCode != http.StatusPreconditionFailed {
		t.Fatalf("expected 412 for stale generation after bundle switch, got %d", staleResp.StatusCode)
	}

	wg.Wait()
}
