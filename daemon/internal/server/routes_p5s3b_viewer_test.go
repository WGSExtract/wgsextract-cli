package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/viewer"
)

type viewerTestFixture struct {
	root           string
	bundleDir      string
	workspaceDir   string
	libraryDir     string
	referenceDir   string
	classicWebDir  string
	classicDistDir string
	configFile     string
	appSettings    string
	inputBAM       string
	fasta          string
	apiToken       string
	srv            *Server
	httpSrv        *httptest.Server
	baseURL        string
}

func writeMinimalWGSExtractBundle(t *testing.T, bundleDir string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(bundleDir, "pages"), 0o755); err != nil {
		t.Fatal(err)
	}
	manifest := `{
		"id": "wgs-extract",
		"name": "WGS Extract",
		"version": "1.0.0",
		"pages": ["settings.json"]
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifest), 0o644); err != nil {
		t.Fatal(err)
	}
	settingsPage := `{
		"id": "settings",
		"title": "Settings",
		"sections": [{
			"id": "settings",
			"title": "Settings",
			"controls": [{
				"id": "wgs_settings",
				"kind": "configEditor",
				"label": "WGS Extract Settings",
				"configFile": { "path": "{{usersWorkspace}}/config.toml" }
			}]
		}]
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "pages", "settings.json"), []byte(settingsPage), 0o644); err != nil {
		t.Fatal(err)
	}
}

func newViewerTestFixture(t *testing.T, extraCfg func(*Config, *viewerTestFixture)) *viewerTestFixture {
	t.Helper()
	root := realServerTempDir(t)
	bundleDir := filepath.Join(root, "bundle")
	workspaceDir := filepath.Join(bundleDir, "users")
	libraryDir := filepath.Join(workspaceDir, "mygenomes")
	referenceDir := filepath.Join(root, "reference")
	classicWebDir := filepath.Join(root, "web")
	classicDistDir := filepath.Join(root, "dist")

	for _, d := range []string{
		bundleDir, workspaceDir, libraryDir, referenceDir,
		filepath.Join(classicWebDir, "vendor", "igv"),
		filepath.Join(classicWebDir, "vendor", "bootstrap-icons"),
		filepath.Join(classicDistDir, "web", "src", "client"),
		filepath.Join(classicDistDir, "shared"),
	} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	writeMinimalWGSExtractBundle(t, bundleDir)

	// Populate viewer HTML, CSS, vendor IGV, client & shared JS assets.
	viewerHTML := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body>viewer</body></html>`
	if err := os.WriteFile(filepath.Join(classicDistDir, "web", "viewer.html"), []byte(viewerHTML), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(classicDistDir, "web", "viewer.css"), []byte(".genome-viewer{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(classicWebDir, "vendor", "igv", "igv.min.js"), []byte("// igv"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(classicWebDir, "vendor", "bootstrap-icons", "bootstrap-icons.css"), []byte("/* bi */"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(classicDistDir, "web", "src", "client", "genome-viewer.js"), []byte("export {};"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(classicDistDir, "shared", "genome-viewer.js"), []byte("export {};"), 0o644); err != nil {
		t.Fatal(err)
	}

	inputBAM := filepath.Join(libraryDir, "sample.bam")
	fasta := filepath.Join(referenceDir, "reference.fa")
	if err := os.WriteFile(inputBAM, []byte("reads"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(inputBAM+".bai", []byte("index"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fasta, []byte(">chr1\nACGT\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fasta+".fai", []byte("chr1\t248956422\t6\t60\t61\nchr19\t58617616\t6\t60\t61\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	configFile := filepath.Join(root, "selected.toml")
	if err := os.WriteFile(configFile, []byte(fmt.Sprintf("mygenomes_library = %q\nreference_library = %q\n", libraryDir, referenceDir)), 0o644); err != nil {
		t.Fatal(err)
	}
	stateJSON, _ := json.Marshal(struct {
		ConfigFilePaths struct {
			WGSSettings string `json:"wgs_settings"`
		} `json:"configFilePaths"`
	}{
		ConfigFilePaths: struct {
			WGSSettings string `json:"wgs_settings"`
		}{WGSSettings: configFile},
	})
	if err := os.WriteFile(filepath.Join(bundleDir, "state.json"), stateJSON, 0o644); err != nil {
		t.Fatal(err)
	}

	appSettings := filepath.Join(root, "app-settings.json")
	apiToken := "viewer-desktop-token-0123456789abcdef"

	f := &viewerTestFixture{
		root:           root,
		bundleDir:      bundleDir,
		workspaceDir:   workspaceDir,
		libraryDir:     libraryDir,
		referenceDir:   referenceDir,
		classicWebDir:  classicWebDir,
		classicDistDir: classicDistDir,
		configFile:     configFile,
		appSettings:    appSettings,
		inputBAM:       inputBAM,
		fasta:          fasta,
		apiToken:       apiToken,
	}

	cfg := Config{
		APIToken:               apiToken,
		BundleRoot:             bundleDir,
		WorkspaceDir:           workspaceDir,
		ConfigFilePath:         configFile,
		AppSupportDir:          filepath.Join(root, "app-support"),
		AppSettingsFilePath:    appSettings,
		ClassicWebDir:          classicWebDir,
		ClassicDistDir:         classicDistDir,
		RemoteViewerConfigFile: filepath.Join(root, "private", "remote-viewer.toml"),
		ViewerReferenceResolver: func(_ context.Context, args []string) (*viewer.ReferenceResult, error) {
			mito := false
			for _, a := range args {
				if a == "--mito-origin" {
					mito = true
				}
			}
			res := &viewer.ReferenceResult{
				Fasta: fasta,
				Locus: "chr1:1-4",
			}
			if mito {
				res.MitoOrigin = "rCRS"
			}
			return res, nil
		},
	}
	if extraCfg != nil {
		extraCfg(&cfg, f)
	}

	srv, err := New(cfg)
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })

	httpSrv := httptest.NewServer(srv.Handler())
	t.Cleanup(httpSrv.Close)
	u, _ := url.Parse(httpSrv.URL)
	port, _ := strconv.Atoi(u.Port())
	srv.SetListenPort(port)

	f.srv = srv
	f.httpSrv = httpSrv
	f.baseURL = httpSrv.URL
	return f
}

func (f *viewerTestFixture) postJSON(t *testing.T, route string, body any, token string) *http.Response {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatalf("marshal body: %v", err)
	}
	req, err := http.NewRequest(http.MethodPost, f.baseURL+route, bytes.NewReader(raw))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	if token != "" {
		req.Header.Set(auth.APITokenHeader, token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST %s: %v", route, err)
	}
	return resp
}

func createRsidSQLiteFixture(t *testing.T, dbPath, build string) {
	t.Helper()
	python, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3/python unavailable")
	}
	script := `
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;")
conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);")
conn.execute("CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER NOT NULL, pos INTEGER NOT NULL);")
conn.execute("INSERT INTO chroms (cid, name) VALUES (1, '19'), (2, '1');")
conn.execute("INSERT INTO rsids (rsid, cid, pos) VALUES (429358, 1, 44908684), (1001, 2, 10);")
conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1'), ('build', ?), ('count', '2');", (sys.argv[2],))
conn.commit()
conn.close()
`
	if out, err := exec.Command(python, "-c", script, dbPath, build).CombinedOutput(); err != nil {
		t.Fatalf("create sqlite fixture: %v (%s)", err, string(out))
	}
}

func TestViewerAssets_CSP_TokenInjection_And_DesktopOnlyGuard(t *testing.T) {
	t.Parallel()
	f := newViewerTestFixture(t, nil)

	// 1. /viewer injects desktop token and applies exact Viewer CSP.
	resp, err := http.Get(f.baseURL + "/viewer")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("/viewer status=%d want 200", resp.StatusCode)
	}
	csp := resp.Header.Get("Content-Security-Policy")
	if csp != viewerContentSecurityPolicy {
		t.Fatalf("/viewer CSP = %q want %q", csp, viewerContentSecurityPolicy)
	}
	if !strings.Contains(string(body), `content="`+f.apiToken+`"`) {
		t.Fatalf("/viewer must inject desktop API token")
	}

	// 2. /viewer/context omits desktop token but keeps Viewer CSP.
	resp, err = http.Get(f.baseURL + "/viewer/context")
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("Content-Security-Policy") != viewerContentSecurityPolicy {
		t.Fatalf("/viewer/context status=%d csp=%q", resp.StatusCode, resp.Header.Get("Content-Security-Policy"))
	}
	if strings.Contains(string(body), f.apiToken) {
		t.Fatalf("/viewer/context must NOT inject desktop API token")
	}

	// 3. Vendored IGV, Bootstrap Icons, viewer.css, /client/*.js, and /shared/*.js serve cleanly.
	for _, p := range []string{
		"/viewer.css",
		"/vendor/igv/igv.min.js",
		"/vendor/bootstrap-icons/bootstrap-icons.css",
		"/client/genome-viewer.js",
		"/shared/genome-viewer.js",
	} {
		r, err := http.Get(f.baseURL + p)
		if err != nil {
			t.Fatal(err)
		}
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status=%d want 200", p, r.StatusCode)
		}
	}

	// 4. Non-desktop / forwarded requests get 403 desktop_only on all viewer pages & assets.
	for _, p := range []string{
		"/viewer",
		"/viewer/context",
		"/viewer.css",
		"/vendor/igv/igv.min.js",
		"/client/genome-viewer.js",
		"/shared/genome-viewer.js",
	} {
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+p, nil)
		req.Header.Set("X-Forwarded-For", "198.51.100.7")
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		var errDoc struct {
			Code string `json:"code"`
		}
		_ = json.NewDecoder(r.Body).Decode(&errDoc)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusForbidden || errDoc.Code != "desktop_only" {
			t.Fatalf("forwarded GET %s: status=%d code=%q want 403 desktop_only", p, r.StatusCode, errDoc.Code)
		}
	}
}

func TestViewerLocalLifecycle_OpenCheckRsidClose_And_SettingsInvalidation(t *testing.T) {
	t.Parallel()
	var readBytes atomic.Int64
	f := newViewerTestFixture(t, func(cfg *Config, _ *viewerTestFixture) {
		cfg.ViewerReadHook = func(r viewer.ByteRead) {
			readBytes.Add(r.Bytes)
		}
	})

	// Install offline rsID SQLite DB for hg38.
	downloads := filepath.Join(f.referenceDir, "downloads")
	if err := os.MkdirAll(downloads, 0o755); err != nil {
		t.Fatal(err)
	}
	createRsidSQLiteFixture(t, filepath.Join(downloads, "dbsnp_common_hg38.rsid.sqlite"), "hg38")

	// Auth required on all viewer POST routes.
	for _, route := range []string{"/api/viewer/open", "/api/viewer/open-context", "/api/viewer/check", "/api/viewer/close", "/api/viewer/rsid"} {
		resp := f.postJSON(t, route, struct{}{}, "wrong-token")
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusUnauthorized {
			t.Fatalf("%s with wrong token: status=%d want 401", route, resp.StatusCode)
		}
	}

	// Open with workspace token + initial rsID!
	resp := f.postJSON(t, "/api/viewer/open", viewerOpenRequest{
		Path:  "{{usersWorkspace}}/mygenomes/sample.bam",
		Locus: "rs429358",
	}, f.apiToken)
	var session viewer.Session
	if err := json.NewDecoder(resp.Body).Decode(&session); err != nil {
		t.Fatalf("decode open response: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || session.ID == "" || session.Locus != "chr19:44908635-44908734" {
		t.Fatalf("unexpected open session: status=%d session=%+v", resp.StatusCode, session)
	}
	if session.Files.Rsids == nil || !session.Files.Rsids.Available {
		t.Fatalf("expected available rsIDs in session: %+v", session.Files.Rsids)
	}

	// Stream bytes via /viewer-data/* with scoped viewer token (and fail without token or via forwarded header).
	trk := session.Files.Tracks[0]
	vTok := trk.Headers[strings.ToLower(viewer.TokenHeader)]
	{
		r, _ := http.Get(f.baseURL + trk.URL)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusUnauthorized {
			t.Fatalf("unauthenticated /viewer-data: status=%d want 401", r.StatusCode)
		}
	}
	{
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		req.Header.Set("X-Forwarded-For", "198.51.100.7")
		r, _ := http.DefaultClient.Do(req)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusForbidden {
			t.Fatalf("forwarded /viewer-data: status=%d want 403", r.StatusCode)
		}
	}
	{
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		req.Header.Set("Range", "bytes=1-3")
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		got, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusPartialContent || string(got) != "ead" {
			t.Fatalf("ranged /viewer-data: status=%d body=%q", r.StatusCode, string(got))
		}
		if readBytes.Load() != 3 {
			t.Fatalf("expected 3 bytes read, got %d", readBytes.Load())
		}
	}

	// Offline rsID lookup via POST /api/viewer/rsid.
	{
		r := f.postJSON(t, "/api/viewer/rsid", viewerRsidRequest{ID: session.ID, Rsid: "RS1001"}, f.apiToken)
		var out viewer.RsidLookupResult
		_ = json.NewDecoder(r.Body).Decode(&out)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || out.Locus != "chr1:1-100" || out.Rsid != "rs1001" {
			t.Fatalf("rsid lookup: status=%d out=%+v", r.StatusCode, out)
		}
	}

	// Traversal through workspace token is refused with 403.
	{
		r := f.postJSON(t, "/api/viewer/open", viewerOpenRequest{Path: "{{usersWorkspace}}/mygenomes/../mygenomes/sample.bam"}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusForbidden {
			t.Fatalf("workspace token traversal: status=%d want 403", r.StatusCode)
		}
	}

	// Track check endpoint.
	outside := filepath.Join(f.root, "outside.bam")
	_ = os.WriteFile(outside, []byte("x"), 0o644)
	unindexed := filepath.Join(f.libraryDir, "unindexed.cram")
	_ = os.WriteFile(unindexed, []byte("x"), 0o644)
	missing := filepath.Join(f.libraryDir, "missing.bam")
	{
		r := f.postJSON(t, "/api/viewer/check", viewerCheckRequest{
			Paths: []string{f.inputBAM, outside, unindexed, missing},
		}, f.apiToken)
		var out viewer.TrackCheckResponse
		_ = json.NewDecoder(r.Body).Decode(&out)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK ||
			!out.Tracks[f.inputBAM].OK ||
			out.Tracks[outside].Problem != "rowOutsideLibrary" ||
			out.Tracks[unindexed].Problem != "rowIndexMissing" ||
			out.Tracks[missing].Problem != "rowTrackMissing" {
			t.Fatalf("unexpected /api/viewer/check response: %+v", out)
		}
	}

	// Changing settings TOML in state.json invalidates existing grant!
	otherCfg := filepath.Join(f.root, "other.toml")
	rawCfg, _ := os.ReadFile(f.configFile)
	_ = os.WriteFile(otherCfg, rawCfg, 0o644)
	_ = os.WriteFile(filepath.Join(f.bundleDir, "state.json"), []byte(fmt.Sprintf(`{"configFilePaths":{"wgs_settings":%q}}`, otherCfg)), 0o644)
	{
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		r, _ := http.DefaultClient.Do(req)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusUnauthorized {
			t.Fatalf("grant after settings change: status=%d want 401", r.StatusCode)
		}
	}

	// Close revokes both file grant and rsID lookup.
	_ = os.WriteFile(filepath.Join(f.bundleDir, "state.json"), []byte(fmt.Sprintf(`{"configFilePaths":{"wgs_settings":%q}}`, f.configFile)), 0o644)
	{
		r := f.postJSON(t, "/api/viewer/close", viewerCloseRequest{ID: session.ID}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("close status=%d", r.StatusCode)
		}
	}
	{
		r := f.postJSON(t, "/api/viewer/rsid", viewerRsidRequest{ID: session.ID, Rsid: "rs1001"}, f.apiToken)
		var out viewer.RsidLookupResult
		_ = json.NewDecoder(r.Body).Decode(&out)
		_ = r.Body.Close()
		if out.Problem != "rsidSearchUnavailable" {
			t.Fatalf("rsid after close: got %+v want rsidSearchUnavailable", out)
		}
	}
}

func TestViewerOpenContext_LibraryResultJobInput_And_OnlineOnlyApprovals(t *testing.T) {
	t.Parallel()
	fileID := strings.Repeat("a", 64)
	onlineFileID := strings.Repeat("b", 64)
	var (
		mu             sync.Mutex
		seenApprovals  []string
		seenTempFile   string
		upstreamServer *httptest.Server
		bamPath        string
		canonLib       string
	)

	f := newViewerTestFixture(t, func(cfg *Config, fx *viewerTestFixture) {
		bamPath = fx.inputBAM
		var err error
		canonLib, err = filepath.EvalSymlinks(fx.libraryDir)
		if err != nil {
			t.Fatal(err)
		}
		recorded, err := os.ReadFile(bamPath)
		if err != nil {
			t.Fatal(err)
		}
		recordedFingerprint := testWGSEFP1(t, recorded)
		upstreamServer = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.RequestURI() {
			case "/v1":
				_ = json.NewEncoder(w).Encode(struct {
					AllowedPaths []string `json:"allowed_paths"`
				}{AllowedPaths: []string{canonLib}})
			case "/v1/library?include_unlisted=1":
				_ = json.NewEncoder(w).Encode(librarySnapshot{
					People: []libraryPersonEntry{{
						Files: []libraryFileEntry{
							{ID: fileID, Location: bamPath, Status: "ready"},
							{ID: onlineFileID, Location: bamPath, Status: "online_only"},
						},
					}},
					Unassigned: []libraryFileEntry{},
				})
			case "/v1/jobs/job-res":
				sz := int64(5)
				ex := true
				_ = json.NewEncoder(w).Encode(jobSnapshot{
					ID:     "job-res",
					Status: "succeeded",
					Result: &jobResultSnapshot{
						Outputs: []jobFileRecord{{
							Path:        bamPath,
							Exists:      &ex,
							SizeBytes:   &sz,
							Metrics:     &jobFileMetrics{Locus: "chr1:2-3"},
							Fingerprint: recordedFingerprint,
						}},
					},
				})
			case "/v1/jobs/job-in":
				sz := int64(5)
				ex := true
				_ = json.NewEncoder(w).Encode(jobSnapshot{
					ID:     "job-in",
					Status: "succeeded",
					Result: &jobResultSnapshot{
						Inputs: []jobFileRecord{{
							Role:      "input",
							Path:      bamPath,
							Exists:    &ex,
							SizeBytes: &sz,
						}},
					},
				})
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}))
		t.Cleanup(upstreamServer.Close)
		upURL, _ := url.Parse(upstreamServer.URL)
		cfg.UpstreamURL = upURL
		cfg.UpstreamToken = "upstream-token-0123456789abcdef0123456789"
		cfg.ViewerReferenceResolver = func(_ context.Context, args []string) (*viewer.ReferenceResult, error) {
			for i := 0; i < len(args)-1; i++ {
				if args[i] == "--approved-online-only-file" {
					fPath := args[i+1]
					raw, rerr := os.ReadFile(fPath)
					if rerr != nil {
						return nil, rerr
					}
					if runtime.GOOS != "windows" {
						if st, serr := os.Stat(fPath); serr == nil && st.Mode().Perm() != 0o600 {
							t.Errorf("approvals file mode=%o want 0600", st.Mode().Perm())
						}
					}
					var list []string
					_ = json.Unmarshal(raw, &list)
					mu.Lock()
					seenTempFile = fPath
					seenApprovals = list
					mu.Unlock()
				}
			}
			return &viewer.ReferenceResult{Fasta: fx.fasta, Locus: "chr1:1-4"}, nil
		}
	})

	// 1. Online-only library file returns trackOnlineOnly naming the file before calling resolver.
	{
		r := f.postJSON(t, "/api/viewer/open-context", struct {
			Source string `json:"source"`
			FileID string `json:"fileId"`
		}{Source: "library", FileID: onlineFileID}, f.apiToken)
		var prob viewer.ProblemResult
		_ = json.NewDecoder(r.Body).Decode(&prob)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || prob.Problem != "trackOnlineOnly" || len(prob.OnlineOnlyPaths) != 1 || prob.OnlineOnlyPaths[0] != f.inputBAM {
			t.Fatalf("online-only context: got %+v", prob)
		}
	}

	// 2. Retrying with approvedOnlineOnly opens viewer, writes private 0600 temp file, and deletes it afterwards!
	{
		r := f.postJSON(t, "/api/viewer/open-context", struct {
			Source             string   `json:"source"`
			FileID             string   `json:"fileId"`
			ApprovedOnlineOnly []string `json:"approvedOnlineOnly"`
		}{Source: "library", FileID: onlineFileID, ApprovedOnlineOnly: []string{f.inputBAM}}, f.apiToken)
		var sess viewer.Session
		_ = json.NewDecoder(r.Body).Decode(&sess)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || sess.ID == "" {
			t.Fatalf("approved open-context failed: status=%d sess=%+v", r.StatusCode, sess)
		}
		mu.Lock()
		tf := seenTempFile
		gotApprovals := append([]string(nil), seenApprovals...)
		mu.Unlock()
		if tf == "" || len(gotApprovals) == 0 {
			t.Fatalf("expected --approved-online-only-file to be passed, got tf=%q approvals=%v", tf, gotApprovals)
		}
		if _, err := os.Stat(tf); !os.IsNotExist(err) {
			t.Fatalf("temp approvals file must be cleaned up after resolver returns")
		}
	}

	// 3. >64 approvals returns onlineOnlyTooMany; relative approval returns 400.
	{
		tooMany := make([]string, 65)
		for i := range tooMany {
			tooMany[i] = filepath.Join(f.root, fmt.Sprintf("f-%d.fa", i))
		}
		r := f.postJSON(t, "/api/viewer/open-context", struct {
			Source             string   `json:"source"`
			FileID             string   `json:"fileId"`
			ApprovedOnlineOnly []string `json:"approvedOnlineOnly"`
		}{Source: "library", FileID: fileID, ApprovedOnlineOnly: tooMany}, f.apiToken)
		var prob viewer.ProblemResult
		_ = json.NewDecoder(r.Body).Decode(&prob)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || prob.Problem != "onlineOnlyTooMany" {
			t.Fatalf(">64 approvals: got status=%d prob=%+v", r.StatusCode, prob)
		}
	}
	{
		r := f.postJSON(t, "/api/viewer/open-context", struct {
			Source             string   `json:"source"`
			FileID             string   `json:"fileId"`
			ApprovedOnlineOnly []string `json:"approvedOnlineOnly"`
		}{Source: "library", FileID: fileID, ApprovedOnlineOnly: []string{"relative/path.fa"}}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusBadRequest {
			t.Fatalf("relative approval: status=%d want 400", r.StatusCode)
		}
	}

	// 4. Saved result opens at recorded locus; modifying file reports trackChanged!
	{
		idx := 0
		r := f.postJSON(t, "/api/viewer/open-context", struct {
			Source             string   `json:"source"`
			JobID              string   `json:"jobId"`
			OutputIndex        *int     `json:"outputIndex"`
			ApprovedOnlineOnly []string `json:"approvedOnlineOnly"`
		}{Source: "result", JobID: "job-res", OutputIndex: &idx, ApprovedOnlineOnly: []string{f.inputBAM}}, f.apiToken)
		var sess viewer.Session
		_ = json.NewDecoder(r.Body).Decode(&sess)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || sess.Locus != "chr1:2-3" {
			t.Fatalf("result open-context: status=%d sess=%+v", r.StatusCode, sess)
		}

		// Same-length content -> trackChanged; the job recorded a fingerprint.
		if err := os.WriteFile(f.inputBAM, []byte("other"), 0o644); err != nil {
			t.Fatal(err)
		}
		changed := f.postJSON(t, "/api/viewer/open-context", map[string]any{
			"source": "result", "jobId": "job-res", "outputIndex": idx, "approvedOnlineOnly": []string{f.inputBAM},
		}, f.apiToken)
		var replaced viewer.ProblemResult
		_ = json.NewDecoder(changed.Body).Decode(&replaced)
		_ = changed.Body.Close()
		if replaced.Problem != "trackChanged" {
			t.Fatalf("same-length replacement: status=%d prob=%+v, want trackChanged", changed.StatusCode, replaced)
		}

		// Modify BAM size -> trackChanged.
		if err := os.WriteFile(f.inputBAM, []byte("replacement-bytes"), 0o644); err != nil {
			t.Fatal(err)
		}
		r2 := f.postJSON(t, "/api/viewer/open-context", struct {
			Source             string   `json:"source"`
			JobID              string   `json:"jobId"`
			OutputIndex        *int     `json:"outputIndex"`
			ApprovedOnlineOnly []string `json:"approvedOnlineOnly"`
		}{Source: "result", JobID: "job-res", OutputIndex: &idx, ApprovedOnlineOnly: []string{f.inputBAM}}, f.apiToken)
		var prob viewer.ProblemResult
		_ = json.NewDecoder(r2.Body).Decode(&prob)
		_ = r2.Body.Close()
		if prob.Problem != "trackChanged" {
			t.Fatalf("tampered output: got %+v want trackChanged", prob)
		}
	}
}

func TestViewerRemoteRoutes_NetworkMode_Consent_Picker_And_CancelInFlight(t *testing.T) {
	t.Parallel()
	remoteToken := "remote-server-bearer-token-0123456789abcdef"
	files := map[string][]byte{
		"/srv/sample.bam":     []byte("0123456789"),
		"/srv/sample.bam.bai": []byte("index"),
		"/srv/ref.fa":         []byte(">chr1\nACGT\n"),
		"/srv/ref.fa.fai":     []byte("chr1\t4\t6\t4\t5\n"),
	}

	var headCount atomic.Int64
	var delayHeadGate chan struct{}
	var delayHeadStarted chan struct{}
	var gateMu sync.Mutex

	remoteSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+remoteToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		if r.URL.Path != "/v1/viewer-file" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.Method == http.MethodHead {
			headCount.Add(1)
			gateMu.Lock()
			started := delayHeadStarted
			gate := delayHeadGate
			delayHeadStarted = nil
			delayHeadGate = nil
			gateMu.Unlock()
			if started != nil && gate != nil {
				close(started)
				select {
				case <-gate:
				case <-r.Context().Done():
					return
				}
			}
		}
		data, ok := files[r.URL.Query().Get("path")]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		br, valid := viewer.ParseByteRange(r.Header.Get("Range"), int64(len(data)), false, 0)
		if !valid {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", len(data)))
			w.Header().Set("Content-Length", "0")
			w.WriteHeader(http.StatusRequestedRangeNotSatisfiable)
			return
		}
		w.Header().Set("ETag", `"v1"`)
		w.Header().Set("Content-Length", strconv.FormatInt(br.End-br.Start+1, 10))
		if br.Partial {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", br.Start, br.End, len(data)))
			w.WriteHeader(http.StatusPartialContent)
		} else {
			w.WriteHeader(http.StatusOK)
		}
		if r.Method != http.MethodHead {
			_, _ = w.Write(data[br.Start : br.End+1])
		}
	}))
	defer remoteSrv.Close()

	var operatorTOML string
	pickerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(viewerNativePickerResult{Path: operatorTOML})
	}))
	defer pickerSrv.Close()
	pu, _ := url.Parse(pickerSrv.URL)
	pickerPort, _ := strconv.Atoi(pu.Port())

	f := newViewerTestFixture(t, func(cfg *Config, fx *viewerTestFixture) {
		operatorTOML = filepath.Join(fx.root, "operator-remote.toml")
		if err := os.WriteFile(operatorTOML, []byte(fmt.Sprintf("url = %q\ntoken = %q\n", remoteSrv.URL+"/v1", remoteToken)), 0o600); err != nil {
			t.Fatal(err)
		}
		cfg.NativePickerPort = pickerPort
	})

	// 1. Initial status is empty {}.
	{
		r := f.postJSON(t, "/api/viewer/remote/status", struct{}{}, f.apiToken)
		var st viewer.RemoteStatus
		_ = json.NewDecoder(r.Body).Decode(&st)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK || st.ID != "" || st.Destination != "" {
			t.Fatalf("initial status=%+v", st)
		}
	}

	// 2. Import via native picker succeeds and never leaks remoteToken.
	var connStatus viewer.RemoteStatus
	{
		r := f.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
			Title:     "Choose configuration",
			RequestID: "import-req-1",
		}, f.apiToken)
		raw, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("import status=%d body=%s", r.StatusCode, string(raw))
		}
		if strings.Contains(string(raw), remoteToken) {
			t.Fatalf("remote token leaked in import response!")
		}
		_ = json.Unmarshal(raw, &connStatus)
		if connStatus.ID == "" || connStatus.Destination != remoteSrv.URL+"/v1" {
			t.Fatalf("unexpected imported status: %+v", connStatus)
		}
	}

	// 3. Before network consent (pending), /api/viewer/remote/open is refused with 403 network_disallowed!
	{
		r := f.postJSON(t, "/api/viewer/remote/open", viewerRemoteOpenRequest{
			RequestID: "open-pending",
			ID:        connStatus.ID,
			Path:      "/srv/sample.bam",
			Index:     "/srv/sample.bam.bai",
			Reference: "/srv/ref.fa",
			Locus:     "chr1:1-4",
			Confirmed: true,
		}, f.apiToken)
		var errDoc struct {
			Code string `json:"code"`
		}
		_ = json.NewDecoder(r.Body).Decode(&errDoc)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusForbidden || errDoc.Code != "network_disallowed" {
			t.Fatalf("pending network consent: status=%d code=%q want 403 network_disallowed", r.StatusCode, errDoc.Code)
		}
	}

	// 4. Enable network consent ("deferred" -> effective mode "low"/"full"), open succeeds!
	{
		r := f.postJSON(t, "/api/network-settings", struct {
			Consent string `json:"consent"`
		}{Consent: "deferred"}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("network-settings status=%d", r.StatusCode)
		}
	}
	var sess viewer.Session
	{
		r := f.postJSON(t, "/api/viewer/remote/open", viewerRemoteOpenRequest{
			RequestID: "open-ok-1",
			ID:        connStatus.ID,
			Path:      "/srv/sample.bam",
			Index:     "/srv/sample.bam.bai",
			Reference: "/srv/ref.fa",
			Locus:     "chr1:1-4",
			Confirmed: true,
		}, f.apiToken)
		raw, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("remote open: status=%d body=%s", r.StatusCode, string(raw))
		}
		if strings.Contains(string(raw), remoteToken) || strings.Contains(string(raw), connStatus.Destination) {
			t.Fatalf("remote session leaked token or destination URL")
		}
		_ = json.Unmarshal(raw, &sess)
	}

	// 5. /viewer-remote-data/* streams ranges cleanly, and refuses when Network mode is switched to "off"!
	trk := sess.Files.Tracks[0]
	vTok := trk.Headers[strings.ToLower(viewer.TokenHeader)]
	{
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		req.Header.Set("Range", "bytes=3-6")
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		got, _ := io.ReadAll(r.Body)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusPartialContent || string(got) != "3456" {
			t.Fatalf("remote range: status=%d body=%q", r.StatusCode, string(got))
		}
	}
	// Switch network mode to "off" -> /viewer-remote-data/* MUST return 403 network_disallowed!
	{
		r := f.postJSON(t, "/api/network-settings", struct {
			Mode string `json:"mode"`
		}{Mode: "off"}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("set network off: status=%d", r.StatusCode)
		}
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		r2, _ := http.DefaultClient.Do(req)
		_ = r2.Body.Close()
		if r2.StatusCode != http.StatusForbidden {
			t.Fatalf("remote data while network off: status=%d want 403", r2.StatusCode)
		}
	}
	// Switch network mode back to "full".
	{
		r := f.postJSON(t, "/api/network-settings", struct {
			Mode string `json:"mode"`
		}{Mode: "full"}, f.apiToken)
		_ = r.Body.Close()
	}

	// 6. Owner close stops an in-flight remote open after first HEAD before disclosing index/reference paths!
	headCount.Store(0)
	started := make(chan struct{})
	gate := make(chan struct{})
	gateMu.Lock()
	delayHeadStarted = started
	delayHeadGate = gate
	gateMu.Unlock()

	ownerID := "inflight-owner-42"
	releaseHead := sync.OnceFunc(func() { close(gate) })
	defer releaseHead()
	type openResult struct {
		status int
		err    error
	}
	openDone := make(chan openResult, 1)
	go func() {
		raw, err := json.Marshal(viewerRemoteOpenRequest{RequestID: ownerID, ID: connStatus.ID, Path: "/srv/sample.bam", Index: "/srv/sample.bam.bai", Reference: "/srv/ref.fa", Locus: "chr1:1-4", Confirmed: true})
		if err != nil {
			openDone <- openResult{err: err}
			return
		}
		req, err := http.NewRequest(http.MethodPost, f.baseURL+"/api/viewer/remote/open", bytes.NewReader(raw))
		if err != nil {
			openDone <- openResult{err: err}
			return
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(auth.APITokenHeader, f.apiToken)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			openDone <- openResult{err: err}
			return
		}
		resp.Body.Close()
		openDone <- openResult{status: resp.StatusCode}
	}()
	select {
	case <-started:
	case result := <-openDone:
		t.Fatalf("remote open ended before HEAD: %+v", result)
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for first HEAD")
	}
	rClose := f.postJSON(t, "/api/viewer/close", viewerCloseRequest{ID: ownerID}, f.apiToken)
	rClose.Body.Close()
	releaseHead()
	select {
	case result := <-openDone:
		if result.err != nil || result.status < 400 {
			t.Fatalf("cancelled remote open: %+v", result)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for remote open completion")
	}

	if headCount.Load() != 1 {
		t.Fatalf("owner close must stop pending open after 1 HEAD, got %d", headCount.Load())
	}

	// 7. Forget revokes all grants and clears status.
	{
		r := f.postJSON(t, "/api/viewer/remote/forget", struct{}{}, f.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("forget status=%d", r.StatusCode)
		}
		req, _ := http.NewRequest(http.MethodGet, f.baseURL+trk.URL, nil)
		req.Header.Set(viewer.TokenHeader, vTok)
		r2, _ := http.DefaultClient.Do(req)
		_ = r2.Body.Close()
		if r2.StatusCode != http.StatusUnauthorized {
			t.Fatalf("grant after forget: status=%d want 401", r2.StatusCode)
		}
		r3 := f.postJSON(t, "/api/viewer/remote/status", struct{}{}, f.apiToken)
		var st viewer.RemoteStatus
		_ = json.NewDecoder(r3.Body).Decode(&st)
		_ = r3.Body.Close()
		if st.ID != "" || st.Destination != "" {
			t.Fatalf("status after forget should be empty, got %+v", st)
		}
	}
}

func TestViewerStaleActivationExplainsSetupAtEveryEntry(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")
	fileID := strings.Repeat("a", 64)
	f := newViewerTestFixture(t, func(cfg *Config, fx *viewerTestFixture) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.RequestURI() {
			case "/v1":
				_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{fx.libraryDir}})
			case "/v1/library?include_unlisted=1":
				_ = json.NewEncoder(w).Encode(librarySnapshot{Unassigned: []libraryFileEntry{{ID: fileID, Location: fx.inputBAM, Status: "ready"}}})
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}))
		t.Cleanup(upstream.Close)
		cfg.UpstreamURL, _ = url.Parse(upstream.URL)
		cfg.UpstreamToken = "upstream-token-0123456789abcdef0123456789"
	})
	opened := f.postJSON(t, "/api/viewer/open", viewerOpenRequest{Path: f.inputBAM}, f.apiToken)
	var session viewer.Session
	if err := json.NewDecoder(opened.Body).Decode(&session); err != nil {
		t.Fatal(err)
	}
	opened.Body.Close()
	if session.ID == "" {
		t.Fatal("fixture did not open session")
	}
	// The next calls use the real installed-runtime resolver, not the fixture.
	f.srv.cfg.ViewerReferenceResolver = nil
	app := filepath.Join(f.root, "app-support", "runtime", "wgsextract-cli", "app")
	prefix := filepath.Join(app, ".pixi", "envs", "dev")
	if err := os.MkdirAll(prefix, 0755); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(map[string]string{"prefix": prefix})
	if err := os.WriteFile(filepath.Join(app, ".pixi", "wgsextract-activation.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	// A distinct BAM exercises supplemental header resolution, not duplicate-track handling.
	extra := filepath.Join(f.libraryDir, "second.bam")
	data, err := os.ReadFile(f.inputBAM)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(extra, data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(extra+".bai", []byte("index"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		route string
		body  any
	}{
		{"/api/viewer/open", viewerOpenRequest{Path: f.inputBAM}},
		{"/api/viewer/open-context", viewerOpenContextRequest{Source: "library", FileID: fileID}},
		{"/api/viewer/add-track", viewerAddTrackRequest{ID: session.ID, Path: extra}},
	} {
		response := f.postJSON(t, tc.route, tc.body, f.apiToken)
		body, _ := io.ReadAll(response.Body)
		response.Body.Close()
		if response.StatusCode != http.StatusServiceUnavailable || !strings.Contains(string(body), "setup_required") || !strings.Contains(string(body), "Run Setup again") {
			t.Fatalf("%s hides Setup repair: %d %s", tc.route, response.StatusCode, body)
		}
	}
}

func TestViewerOpenReportsCliUpdateRequired(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("the stand-in Python is a POSIX shell script")
	}
	for _, tc := range []struct{ name, script, want string }{
		{"script names the problem", `echo '{"problem": "cliUpdateRequired"}'`, "cliUpdateRequired"},
		{"script fails", "exit 1", "headerToolMissing"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			python := filepath.Join(t.TempDir(), "python")
			if err := os.WriteFile(python, []byte("#!/bin/sh\n"+tc.script+"\n"), 0o755); err != nil {
				t.Fatal(err)
			}
			f := newViewerTestFixture(t, func(cfg *Config, _ *viewerTestFixture) {
				scripts := filepath.Join(cfg.BundleRoot, "scripts")
				if err := os.MkdirAll(scripts, 0o755); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(scripts, "viewer_reference.py"), nil, 0o644); err != nil {
					t.Fatal(err)
				}
				cfg.PythonExecutable = python
				cfg.ViewerReferenceResolver = nil
			})
			resp := f.postJSON(t, "/api/viewer/open", viewerOpenRequest{Path: "{{usersWorkspace}}/mygenomes/sample.bam"}, f.apiToken)
			defer func() { _ = resp.Body.Close() }()
			var problem viewer.ProblemResult
			if err := json.NewDecoder(resp.Body).Decode(&problem); err != nil {
				t.Fatal(err)
			}
			if resp.StatusCode != http.StatusOK || problem.Problem != tc.want {
				t.Fatalf("status=%d problem=%q, want %q", resp.StatusCode, problem.Problem, tc.want)
			}
		})
	}
}

func TestVendorAssetDirectoryReturnsNotFound(t *testing.T) {
	f := newViewerTestFixture(t, nil)
	if err := os.Mkdir(filepath.Join(f.classicWebDir, "vendor", "bootstrap-icons", "fonts"), 0o755); err != nil {
		t.Fatal(err)
	}
	resp, err := http.Get(f.baseURL + "/vendor/bootstrap-icons/fonts")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("directory status = %d, want 404", resp.StatusCode)
	}
}
