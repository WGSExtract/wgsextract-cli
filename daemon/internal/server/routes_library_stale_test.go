package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestNativeLibraryStaleWhileRevalidateAndRemoteRedaction(t *testing.T) {
	base := realServerTempDir(t)
	libRoot := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}

	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	bamBytes := buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	aliceBAM := filepath.Join(aliceDir, "alice.bam")
	if err := os.WriteFile(aliceBAM, bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	unlistedVCF := filepath.Join(aliceDir, "secret_unlisted.vcf.gz")
	if err := os.WriteFile(unlistedVCF, buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	aliceTOML := `
alignment = "alice.bam"

[entry]
name = "Alice"
note = "Private family note"
relationship = "Sister"

[[files]]
path = "alice.bam"
role = "alignment"
origin = "lab"

[[files]]
path = "secret_unlisted.vcf.gz"
role = "vcf"
origin = "generated"
hidden = true
`
	if err := os.WriteFile(filepath.Join(aliceDir, library.GenomeConfigFileName), []byte(aliceTOML), 0o644); err != nil {
		t.Fatal(err)
	}

	// Person with unreadable genome-config.toml (must stay redacted/hidden on remote stale_ok=1!).
	hiddenDir := filepath.Join(libRoot, "UnreadablePerson")
	if err := os.MkdirAll(hiddenDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(hiddenDir, "hidden.bam"), bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(hiddenDir, library.GenomeConfigFileName), []byte("[[[ invalid toml"), 0o644); err != nil {
		t.Fatal(err)
	}

	regPath := filepath.Join(stateDir, "library.json")
	if err := os.WriteFile(regPath, []byte(`{"version":1,"people":{},"files":{}}`), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Warm the SSD cache with svc1, then close svc1 (simulating daemon shutdown).
	libOpts := library.Options{
		AllowedRoots:  []string{libRoot},
		MyGenomesRoot: libRoot,
		RegistryPath:  regPath,
		CacheDir:      stateDir,
	}
	svc1 := library.NewService(libOpts)
	if _, err := svc1.Snapshot(context.Background(), library.SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("warm Snapshot: %v", err)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// 2. While daemon is stopped, add a new person Bob on disk.
	bobDir := filepath.Join(libRoot, "Bob")
	if err := os.MkdirAll(bobDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, "bob.bam"), bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(3 * time.Second)
	_ = os.Chtimes(libRoot, future, future)

	// 3. Start a fresh daemon Server with svc2 (cold process, SSD-warmed cache).
	svc2 := library.NewService(libOpts)
	cfgPath := filepath.Join(stateDir, "config.toml")
	sessionsPath := filepath.Join(stateDir, "remote-sessions.json")
	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     stateDir,
		ConfigFilePath:   cfgPath,
		SessionsFilePath: sessionsPath,
		PasswordCrypto:   &fastCrypto,
		RemoteBindHosts:  []string{"127.0.0.1"},
		DiscoverAddresses: func(extra []string) (DiscoveredRemoteAddresses, error) {
			return BuildRemoteAddresses(AddressDiscoveryInput{
				IPs:               []netip.Addr{netip.MustParseAddr("192.0.2.10")},
				HostName:          "example.test",
				ExtraAllowedHosts: extra,
			}), nil
		},
		NativeLibrary: svc2,
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 4. Stage 1: GET /v1/library?include_unlisted=1&stale_ok=1 returns SSD-cached snapshot IMMEDIATELY
	// with X-WGSE-Library-Stale: 1 (only Alice + UnreadablePerson, before Bob is revalidated).
	respStale, rawStale := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1&stale_ok=1", nil, desktopHeaders)
	if respStale.StatusCode != http.StatusOK {
		t.Fatalf("stale GET /v1/library = %d %s", respStale.StatusCode, rawStale)
	}
	if respStale.Header.Get("X-WGSE-Library-Stale") != "1" {
		t.Fatalf("expected X-WGSE-Library-Stale: 1, got %q", respStale.Header.Get("X-WGSE-Library-Stale"))
	}
	var staleLib library.Library
	if err := json.Unmarshal([]byte(rawStale), &staleLib); err != nil {
		t.Fatalf("unmarshal staleLib: %v", err)
	}
	hasBobInStale := false
	for _, p := range staleLib.People {
		if p.Name == "Bob" {
			hasBobInStale = true
		}
	}
	if hasBobInStale {
		t.Fatalf("expected stale Stage-1 snapshot not to contain Bob yet, got %+v", staleLib.People)
	}
	if len(staleLib.Unlisted) != 1 || staleLib.Unlisted[0].Name != "secret_unlisted.vcf.gz" {
		t.Fatalf("expected unlisted file in stale desktop snapshot, got %+v", staleLib.Unlisted)
	}

	// 5. Stage 2: fresh GET /v1/library?include_unlisted=1 coalesces onto background revalidation
	// and returns updated snapshot WITH Bob and WITHOUT X-WGSE-Library-Stale header!
	respFresh, rawFresh := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if respFresh.StatusCode != http.StatusOK {
		t.Fatalf("fresh GET /v1/library = %d %s", respFresh.StatusCode, rawFresh)
	}
	if got := respFresh.Header.Get("X-WGSE-Library-Stale"); got != "" {
		t.Fatalf("expected no X-WGSE-Library-Stale header on fresh GET, got %q", got)
	}
	var freshLib library.Library
	if err := json.Unmarshal([]byte(rawFresh), &freshLib); err != nil {
		t.Fatalf("unmarshal freshLib: %v", err)
	}
	hasBobInFresh := false
	for _, p := range freshLib.People {
		if p.Name == "Bob" {
			hasBobInFresh = true
		}
	}
	if !hasBobInFresh {
		t.Fatalf("expected fresh Stage-2 snapshot to include Bob, got %+v", freshLib.People)
	}

	// 6. Query validation rejects malformed RawQuery escapes, bad stale_ok, and unknown params.
	for _, bad := range []string{
		"/v1/library?stale_ok=2",
		"/v1/library?stale_ok=1&foo=bar",
		"/v1/library?stale_ok=1&%ZZ",
		"/api/next/library?include_unlisted=1",
		"/api/next/library?stale_ok=true",
		"/api/next/library?%ZZ",
	} {
		if r, _ := doJSONString(t, client, http.MethodGet, ts.URL+bad, nil, desktopHeaders); r.StatusCode != http.StatusBadRequest {
			t.Fatalf("expected 400 for %s, got %d", bad, r.StatusCode)
		}
	}

	// 7. Enable remote access and verify remote GET /api/next/library?stale_ok=1 NEVER serves a stale
	// snapshot (always fresh + RedactForRemote()) so newly hidden people/files are NEVER disclosed!
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "remote-secret-123"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable remote: %d %+v", enableResp.StatusCode, enableData)
	}
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", int(enableData["remotePort"].(float64)))
	loginResp, _ := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "remote-secret-123"},
		map[string]string{"Origin": remoteBase},
	)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login: %d", loginResp.StatusCode)
	}
	var sessionCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}

	// Hide Bob via library.json visibility + removed person AFTER Bob was already cached in svc2,
	// then query remote ?stale_ok=1 and assert Bob and bob.bam are excluded!
	bobBAMPath := filepath.Join(bobDir, "bob.bam")
	if resolvedBob, rerr := filepath.EvalSymlinks(bobBAMPath); rerr == nil {
		bobBAMPath = resolvedBob
	}
	var bobPersonID string
	for _, p := range freshLib.People {
		if p.Name == "Bob" {
			bobPersonID = p.ID
		}
	}
	if bobPersonID == "" {
		t.Fatalf("expected Bob person ID in freshLib: %+v", freshLib.People)
	}
	hiddenReg := fmt.Sprintf(
		`{"revision":"rev-hide-bob","people":{%q:{"removed":true}},"visibility":{%q:{"location":%q,"hidden":true}}}`,
		bobPersonID,
		library.PathID(bobBAMPath),
		bobBAMPath,
	)
	if err := os.WriteFile(regPath, []byte(hiddenReg), 0o600); err != nil {
		t.Fatal(err)
	}
	regFuture := time.Now().Add(5 * time.Second)
	_ = os.Chtimes(regPath, regFuture, regFuture)

	remoteStaleResp, rawRemoteStale := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library?stale_ok=1", nil, map[string]string{
		"Cookie": sessionCookie,
	})
	if remoteStaleResp.StatusCode != http.StatusOK {
		t.Fatalf("remote stale GET /api/next/library = %d %s", remoteStaleResp.StatusCode, rawRemoteStale)
	}
	if got := remoteStaleResp.Header.Get("X-WGSE-Library-Stale"); got != "" {
		t.Fatalf("remote /api/next/library?stale_ok=1 must NEVER serve stale (got X-WGSE-Library-Stale=%q)", got)
	}
	for _, forbidden := range []string{
		libRoot,
		aliceDir,
		"Private family note",
		"secret_unlisted.vcf.gz",
		"UnreadablePerson",
		"hidden.bam",
		"bob.bam",
		`"Bob"`,
		`"location"`,
		`"folder"`,
		`"selection"`,
	} {
		if strings.Contains(rawRemoteStale, forbidden) {
			t.Fatalf("remote /api/next/library?stale_ok=1 leaked %q:\n%s", forbidden, rawRemoteStale)
		}
	}

	// 8. Remote stale_ok=1 MUST still fail closed (503) if library.json becomes unreadable.
	if err := os.WriteFile(regPath, []byte("{corrupt"), 0o600); err != nil {
		t.Fatal(err)
	}
	remoteFailResp, _ := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library?stale_ok=1", nil, map[string]string{
		"Cookie": sessionCookie,
	})
	if remoteFailResp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 fail-closed on remote stale_ok=1 with unreadable library.json, got %d", remoteFailResp.StatusCode)
	}
}

func TestFailedWorkspaceMoveLibraryOnlyReopensService(t *testing.T) {
	oldWS := realServerTempDir(t)
	newWS := realServerTempDir(t)
	libRoot := realServerTempDir(t)
	cacheDir := realServerTempDir(t)

	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{libRoot},
		CacheDir:     cacheDir,
	})

	// Library-only mode: NativeLibrary is configured while NativeJobManager is nil.
	srv, err := New(Config{
		APIToken:       testDesktopToken,
		WorkspaceDir:   oldWS,
		ConfigFilePath: filepath.Join(oldWS, "config.toml"),
		NativeLibrary:  libSvc,
		WorkspaceMoveFunc: func(_ context.Context, _ WorkspaceMoveTarget, _ func(map[string]any)) (string, error) {
			return "", fmt.Errorf("simulated disk full during workspace move")
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL}

	// Warm library cache before failed workspace move.
	r0, b0 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if r0.StatusCode != http.StatusOK || !strings.Contains(b0, "Alice") {
		t.Fatalf("initial GET /v1/library = %d %s", r0.StatusCode, b0)
	}

	// Trigger failed workspace move.
	moveResp, moveBody := doJSONString(t, client, http.MethodPost, ts.URL+"/api/workspace-location/move", map[string]any{
		"folder": newWS,
	}, desktopHeaders)
	if moveResp.StatusCode != http.StatusOK || !strings.Contains(moveBody, `"type":"error"`) {
		t.Fatalf("expected error event on failed move, got %d %s", moveResp.StatusCode, moveBody)
	}

	// After failed move in library-only mode, nativeLibrary MUST be reopened (NOT left closed!).
	// First GET repopulates the reopened service; then adding Bob + calling ?stale_ok=1 proves
	// both background revalidation (bgClosed == false) and live cache flushing work cleanly.
	rReopened, bReopened := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if rReopened.StatusCode != http.StatusOK || !strings.Contains(bReopened, "Alice") {
		t.Fatalf("expected reopened library GET to serve Alice, got %d %s", rReopened.StatusCode, bReopened)
	}

	bobDir := filepath.Join(libRoot, "Bob")
	if err := os.MkdirAll(bobDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, "bob.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(3 * time.Second)
	_ = os.Chtimes(libRoot, future, future)

	rStale, bStale := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1&stale_ok=1", nil, desktopHeaders)
	if rStale.StatusCode != http.StatusOK || rStale.Header.Get("X-WGSE-Library-Stale") != "1" {
		t.Fatalf("expected reopened library to serve warm stale snapshot after failed move, got %d stale=%q body=%s",
			rStale.StatusCode, rStale.Header.Get("X-WGSE-Library-Stale"), bStale)
	}
	rFresh, bFresh := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if rFresh.StatusCode != http.StatusOK || !strings.Contains(bFresh, "Bob") {
		t.Fatalf("expected reopened library fresh GET to include Bob, got %d %s", rFresh.StatusCode, bFresh)
	}
}

func TestFailedWorkspaceMoveRestoresLibraryWhenJobsReopenFails(t *testing.T) {
	oldWS := realServerTempDir(t)
	newWS := realServerTempDir(t)
	libRoot := realServerTempDir(t)
	cacheDir := realServerTempDir(t)
	jobsDir := filepath.Join(oldWS, "jobs")

	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	jobMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{libRoot},
	}))
	if err != nil {
		t.Fatalf("jobs.NewManager: %v", err)
	}
	defer func() { _ = jobMgr.Close(context.Background()) }()

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{libRoot},
		CacheDir:     cacheDir,
	})

	// During the failed workspace move, replace jobsDir with a regular file so jobs.NewManager
	// fails on rollback while library rollback must still succeed and publish a live service!
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     oldWS,
		ConfigFilePath:   filepath.Join(oldWS, "config.toml"),
		NativeJobManager: jobMgr,
		NativeLibrary:    libSvc,
		WorkspaceMoveFunc: func(_ context.Context, _ WorkspaceMoveTarget, _ func(map[string]any)) (string, error) {
			_ = os.RemoveAll(jobsDir)
			_ = os.WriteFile(jobsDir, []byte("blocker-file"), 0o600)
			return "", fmt.Errorf("simulated move failure")
		},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL}

	// Trigger failed move where jobs.NewManager also fails during rollback.
	moveResp, moveBody := doJSONString(t, client, http.MethodPost, ts.URL+"/api/workspace-location/move", map[string]any{
		"folder": newWS,
	}, desktopHeaders)
	if moveResp.StatusCode != http.StatusOK ||
		!strings.Contains(moveBody, `"type":"error"`) ||
		!strings.Contains(moveBody, "could not restart job manager") {
		t.Fatalf("expected error event reporting job manager restart failure, got %d %s", moveResp.StatusCode, moveBody)
	}

	// Library service MUST still be restored and live even though job manager restart failed!
	rAfter, bAfter := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if rAfter.StatusCode != http.StatusOK || !strings.Contains(bAfter, "Alice") {
		t.Fatalf("expected restored library service after failed job-manager rollback, got %d %s", rAfter.StatusCode, bAfter)
	}
	rStale, bStale := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1&stale_ok=1", nil, desktopHeaders)
	if rStale.StatusCode != http.StatusOK || rStale.Header.Get("X-WGSE-Library-Stale") != "1" {
		t.Fatalf("expected live stale_ok=1 on restored library service, got %d stale=%q body=%s",
			rStale.StatusCode, rStale.Header.Get("X-WGSE-Library-Stale"), bStale)
	}
}
