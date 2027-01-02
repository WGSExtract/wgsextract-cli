package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestClassicProblemReport(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX fixture")
	}
	root := t.TempDir()
	write := func(name, text string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(root, name), []byte(text), 0700); err != nil {
			t.Fatal(err)
		}
	}
	write("manifest.json", `{"id":"wgs-extract","displayName":"Fixture","summary":"Fixture","pages":[]}`)
	if err := os.Mkdir(filepath.Join(root, ".last-results"), 0700); err != nil {
		t.Fatal(err)
	}
	write(".last-results/last-failed.json", `{}`)
	const link = "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&labels=bug&title=Sample%20A&diagnostics=synthetic"
	write("fixture", `#!/bin/sh
[ "$2" = wgsextract_cli.core.issue_report.classic ] || exit 1
read -r request || true
case "$request" in
  *'"mode":"full"'*last-failed.json*) ;;
  *'"mode":"redacted"'*'"run":""'*) ;;
  *) exit 2;;
esac
echo '{"url":"`+link+`","local":"full text","shortened":true}'
`)
	var opened []string
	crypto := fastTestPasswordCrypto()
	hash, err := crypto.HashPassword("test-password-123")
	if err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken: testDesktopToken, BundleRoot: root, WorkspaceDir: root,
		AppSettingsFilePath: filepath.Join(root, "settings.json"),
		RemotePasswordHash:  hash, PasswordCrypto: &crypto,
		PreflightEvaluator: &jobs.PythonPreflightEvaluator{Executable: filepath.Join(root, "fixture")},
		DetectNetworkCost:  func() string { return "unconstrained" },
		OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			opened = append(opened, strings.Join(cmd.Args, " "))
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	post := func(path string, body map[string]any, want int) map[string]any {
		t.Helper()
		resp, data := doJSON(t, ts.Client(), http.MethodPost, ts.URL+path, body, hdr)
		if resp.StatusCode != want {
			t.Fatalf("%s: got %d want %d: %v", path, resp.StatusCode, want, data)
		}
		return data
	}
	const preview = "/api/classic/problem-report/preview"
	const open = "/api/classic/problem-report/open"
	cookie := makeRemoteSessionCookie(t, ts, ts.Client())
	for _, path := range []string{preview, open} {
		resp, _ := doRawJSON(t, ts.Client(), http.MethodPost, ts.URL+path, map[string]any{"mode": "full"}, map[string]string{"Cookie": cookie.String(), "X-Forwarded-For": "10.0.0.5"})
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("remote %s: %d", path, resp.StatusCode)
		}
	}
	post(preview, map[string]any{"mode": "other"}, 400)
	// With no last.json, the helper receives the default mode and an empty run, not a client path.
	post(preview, map[string]any{"run": "/synthetic/unrelated.log"}, 200)
	draft := post(preview, map[string]any{"lastFailed": true, "mode": "full"}, 200)
	if draft["local"] != "full text" || draft["url"] != link || draft["shortened"] != true {
		t.Fatal(draft)
	}
	request := map[string]any{"id": draft["id"], "mode": "full", "confirmed": true}
	post(open, request, 403)
	post("/api/network-settings", map[string]any{"consent": "accepted", "mode": "full"}, 200)
	post(open, map[string]any{"id": draft["id"], "mode": "full"}, 400)
	post(open, map[string]any{"id": draft["id"], "mode": "redacted", "confirmed": true}, 409)
	post("/api/next/problem-report/open", request, 409)
	if len(opened) != 0 {
		t.Fatal(opened)
	}
	post(open, request, 200)
	post(open, request, 409)
	stale := post(preview, map[string]any{"lastFailed": true, "mode": "full"}, 200)
	srv.UpdateNativeJobManager(nil, true)
	post(open, map[string]any{"id": stale["id"], "mode": "full", "confirmed": true}, 409)
	write("fixture", "#!/bin/sh\necho 'No module named wgsextract_cli.core.issue_report.classic' >&2\nexit 1\n")
	if response := post(preview, map[string]any{}, 503); response["code"] != "report_update_required" {
		t.Fatal(response)
	}
	write("fixture", "#!/bin/sh\nexit 65\n")
	if response := post(preview, map[string]any{}, 413); response["code"] != "report_too_large" {
		t.Fatal(response)
	}
	if len(opened) != 1 || opened[0] != link {
		t.Fatal(opened)
	}
}

func TestClassicProblemReportRealPython(t *testing.T) {
	py := os.Getenv("WGSE_PYTHON")
	if py == "" {
		t.Skip("requires WGSE_PYTHON with CLI dependencies")
	}
	root := realServerTempDir(t)
	src, err := filepath.Abs("../../../src")
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(root, "scheduler")
	for _, name := range []string{dir, filepath.Join(root, ".last-results")} {
		if err := os.Mkdir(name, 0700); err != nil {
			t.Fatal(err)
		}
	}
	write := func(name string, content string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(root, name), []byte(content), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("manifest.json", `{"id":"wgs-extract","displayName":"Fixture","summary":"Fixture","pages":[]}`)
	write("config.toml", `state_directory = '`+filepath.Join(root, "state")+`'`)
	const id = "aaaaaaaa-3294-4222-8333-444444444444"
	result := map[string]any{
		"run":        map[string]any{"id": "48b8ad645ab0443d907dd83f0e3e36b2"},
		"provenance": map[string]any{"started": "2026-04-12T00:00:00Z", "finished": "2026-04-12T00:00:01Z", "argv": []any{"inspect", "--input", "synthetic-command.bam"}},
		"metrics":    map[string]any{"zero": json.Number("0.0"), "depth": json.Number("30.0")},
		"details":    map[string]any{"rows": []any{map[string]any{"value": json.Number("7.0")}}},
		"warnings":   []any{}, "error": nil,
	}
	writeSavedJob(t, dir, id, "inspect", map[string]any{}, result)
	write("scheduler/"+id+".log", "selected synthetic job output")
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: dir, Allowed: []string{root}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	var opened string
	srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: root, WorkspaceDir: root, AppSettingsFilePath: filepath.Join(root, "settings.json"), NativeJobManager: mgr,
		PreflightEvaluator: &jobs.PythonPreflightEvaluator{Executable: py, Env: append(os.Environ(), "PYTHONPATH="+src, "HOME="+root, "USERPROFILE="+root), Cwd: root},
		DetectNetworkCost:  func() string { return "unconstrained" }, OpenerLauncher: func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			opened = strings.Join(cmd.Args, " ")
			return nil
		}})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	// Use Classic's HTTP decoder and save path: the scheduler retains 30.0,
	// but the desktop's compact copy serializes that number as 30.
	upstream, err := New(Config{CLIOnly: true, APIToken: testDesktopToken, NativeJobManager: mgr})
	if err != nil {
		t.Fatal(err)
	}
	defer upstream.Close()
	jobsServer, _ := startDesktopTestServer(t, upstream)
	endpoint, err := url.Parse(jobsServer.URL)
	if err != nil {
		t.Fatal(err)
	}
	job, err := srv.fetchJobRecord(workspaceSnapshot{upstream: endpoint, upstreamToken: testDesktopToken}, id)
	if err != nil {
		t.Fatal(err)
	}
	compact, ok := job["result"].(map[string]any)
	if !ok || compact["provenance"] != nil {
		t.Fatal("expected the compact job result without provenance")
	}
	compact["schema"] = runner.ResultDocumentFormatV1
	srv.saveLastResultDocument(root, runner.ParseResultDocument(compact, runner.ResultDocumentFormatV1))
	if srv.readLastResultDocPaths(root) == nil {
		t.Fatal("missing saved Classic result")
	}
	ts, _ := startDesktopTestServer(t, srv)
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	r, draft := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/classic/problem-report/preview", map[string]any{"mode": "full"}, hdr)
	local, _ := draft["local"].(string)
	if r.StatusCode != 200 || !strings.Contains(local, "selected synthetic job output") || !strings.Contains(local, "synthetic-command.bam") || draft["logStatus"] != "available" || opened != "" {
		t.Fatalf("preview: %d, code %v, log status %v", r.StatusCode, draft["code"], draft["logStatus"])
	}
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings", map[string]any{"consent": "accepted", "mode": "full"}, hdr)
	r, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/classic/problem-report/open", map[string]any{"id": draft["id"], "confirmed": true, "mode": "full"}, hdr)
	if r.StatusCode != 200 || opened == "" || opened != draft["url"] {
		t.Fatal("opener did not receive preview URL")
	}
}

// Probe publication from another goroutine at both ends of open admission.
// A successful write lock would allow a workspace switch after validation.
func TestClassicProblemReportOpenSerializesWorkspacePublication(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "manifest.json"), []byte(`{"id":"wgs-extract","displayName":"Fixture","pages":[]}`), 0600); err != nil {
		t.Fatal(err)
	}
	var srv *Server
	publicationAllowed := func() bool {
		result := make(chan bool)
		go func() {
			ok := srv.workspaceMu.TryLock()
			if ok {
				srv.workspaceMu.Unlock()
			}
			result <- ok
		}()
		return <-result
	}
	var atTake, atOpen bool
	opened := 0
	var err error
	srv, err = New(Config{
		APIToken: testDesktopToken, BundleRoot: root, WorkspaceDir: root,
		AppSettingsFilePath: filepath.Join(root, "settings.json"),
		DetectNetworkCost:   func() string { return "unconstrained" },
		OpenerLauncher: func(_ context.Context, _ opener.Command, _ opener.Options) error {
			atOpen = publicationAllowed()
			opened++
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings", map[string]any{"consent": "accepted", "mode": "full"}, hdr)
	snap, herr := srv.snapshotBundleForRequest(context.Background(), nil)
	if herr != nil {
		t.Fatal(herr)
	}
	scope := classicReportScope(snap, srv.currentWorkspaceGen(), "full")
	const link = "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&title=fixture&diagnostics=synthetic"
	id := srv.problemReportDrafts.put(link, scope)
	stale := srv.problemReportDrafts.put(link, scope)
	srv.problemReportDrafts.now = func() time.Time {
		atTake = publicationAllowed()
		return time.Now()
	}
	resp, data := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/classic/problem-report/open", map[string]any{"id": id, "mode": "full", "confirmed": true}, hdr)
	if resp.StatusCode != 200 || opened != 1 {
		t.Fatalf("open: %d %v, launches %d", resp.StatusCode, data, opened)
	}
	if atTake || atOpen {
		t.Errorf("workspace publication admitted during draft consumption=%v or launcher admission=%v", atTake, atOpen)
	}
	// Publication is not held after admission; it invalidates the remaining draft.
	srv.UpdateNativeJobManager(nil, true)
	resp, data = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/classic/problem-report/open", map[string]any{"id": stale, "mode": "full", "confirmed": true}, hdr)
	if resp.StatusCode != 409 || opened != 1 {
		t.Fatalf("stale open: %d %v, launches %d", resp.StatusCode, data, opened)
	}
}
