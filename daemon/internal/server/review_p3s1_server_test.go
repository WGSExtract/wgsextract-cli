package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func enableAndLoginRemote(t *testing.T, client *http.Client, desktopURL string) (remoteBase, sessionCookie string) {
	t.Helper()
	enableResp, enableData := doJSON(t, client, http.MethodPost, desktopURL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "remote-secret-123"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": desktopURL},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable remote failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	remoteBase = fmt.Sprintf("http://127.0.0.1:%d", remotePort)

	loginResp, loginData := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "remote-secret-123"},
		map[string]string{"Origin": remoteBase},
	)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login failed: %d %+v", loginResp.StatusCode, loginData)
	}
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}
	if sessionCookie == "" {
		t.Fatal("missing remote session cookie")
	}
	return remoteBase, sessionCookie
}

// Findings 2 (P0), 3 (P0), 10 (P1), and P2 wire keys tested over real HTTP responses.
func TestRemoteHTTPResponseRedactsEmbeddedPathsExclusionsAndNativeOnlyKeys(t *testing.T) {
	t.Parallel()
	libRoot := realServerTempDir(t)
	aliceDir := filepath.Join(libRoot, "alice_folder")
	bobDir := filepath.Join(libRoot, "bob_folder")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(bobDir, 0o755); err != nil {
		t.Fatal(err)
	}

	bamBytes := buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.bam"), bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "excluded_secret.bam"), bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	// dFASTA with embedded Unix path in caller and Windows path in reference.
	dfnaContent := ">chr1 [LN=248956422] [reference=C:\\Refs\\private\\hs38.fa] [caller=/opt/custom/bin/caller]\nACGT\n"
	if err := os.WriteFile(filepath.Join(aliceDir, "custom.dfna"), []byte(dfnaContent), 0o644); err != nil {
		t.Fatal(err)
	}
	// Compute wgse-fp1 for alice.bam so wgsextract.sample.toml facts apply!
	dirFD, err := confined.OpenDirNoFollow(aliceDir)
	if err != nil {
		t.Fatal(err)
	}
	aliceFP, err := library.ComputeFingerprint(dirFD, "alice.bam")
	_ = dirFD.Close()
	if err != nil {
		t.Fatal(err)
	}

	// Catalog with embedded Unix AND Windows paths in note, name, relationship, first_tested,
	// plus [entry].excluded with NO [[files]] record for excluded_secret.bam.
	unixHome := "/" + "Users" + "/tester"
	winHome := `C:\` + "Users" + `\tester`
	aliceCfg := fmt.Sprintf(`
[entry]
name = "Alice %s/home"
note = "Original: %s/private/sample.bam and %s\\secret\\copy.bam"
relationship = "Sister at D:\\Family\\records"
first_tested = "/var/tmp/2024"
excluded = ["excluded_secret.bam"]
`, unixHome, unixHome, strings.ReplaceAll(winHome, `\`, `\\`))
	if err := os.WriteFile(filepath.Join(aliceDir, library.GenomeConfigFileName), []byte(aliceCfg), 0o644); err != nil {
		t.Fatal(err)
	}
	// Workspace TOML with embedded paths in detected build and sex.method.
	wsTOML := fmt.Sprintf(`
schema = "wgsextract.sample/1"

[detected."alice.bam"]
fingerprint = %q

[detected."alice.bam".build]
value = "C:\\builds\\hg38"
version = 4

[detected."alice.bam".sex]
value = "Female"
method = "%s/scripts/sex_check.py"
confidence = "high"
version = 8
`, aliceFP, unixHome)
	if err := os.WriteFile(filepath.Join(aliceDir, library.WorkspaceFileName), []byte(wsTOML), 0o644); err != nil {
		t.Fatal(err)
	}

	// Normal clean person Bob + paired FASTQ + online-only file to verify P2 wire key parity.
	if err := os.WriteFile(filepath.Join(bobDir, "bob.bam"), bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, "reads_R1.fastq.gz"), buildServerTestBGZF(t, []byte("@r\nAC\n+\nII\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, "reads_R2.fastq.gz"), buildServerTestBGZF(t, []byte("@r\nAC\n+\nII\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	onlineBAM := filepath.Join(bobDir, "cloud_bob.bam")
	if err := os.WriteFile(onlineBAM, []byte("placeholder"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, library.GenomeConfigFileName), []byte("[entry]\nname = \"Bob Example\"\nrelationship = \"Brother\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots:  []string{libRoot},
		MyGenomesRoot: libRoot,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return p == onlineBAM, nil
		},
	})

	wsDir := realServerTempDir(t)
	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     wsDir,
		ConfigFilePath:   filepath.Join(wsDir, "config.toml"),
		SessionsFilePath: filepath.Join(wsDir, "remote-sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
		DiscoverAddresses: func(extra []string) (DiscoveredRemoteAddresses, error) {
			return BuildRemoteAddresses(AddressDiscoveryInput{
				IPs:               []netip.Addr{netip.MustParseAddr("192.0.2.10")},
				HostName:          "example.test",
				ExtraAllowedHosts: extra,
			}), nil
		},
		NativeLibrary: libSvc,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken}

	// Check P2 wire-key parity on desktop summary & include_unlisted=1, plus desktop selection!
	respFull, rawFull := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if respFull.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/library?include_unlisted=1: %d %s", respFull.StatusCode, rawFull)
	}
	for _, bannedKey := range []string{`"online_only":`, `"ref_signature":`, `"companion_ids":`} {
		if strings.Contains(rawFull, bannedKey) {
			t.Fatalf("desktop /v1/library leaked native-only wire key %s:\n%s", bannedKey, rawFull)
		}
	}
	var fullLib library.Library
	if err := json.Unmarshal([]byte(rawFull), &fullLib); err != nil {
		t.Fatal(err)
	}
	// Verify desktop selection is populated on local files and omitted on online-only files!
	foundBobSel := false
	for _, p := range fullLib.People {
		if p.Name == "Bob Example" {
			for _, f := range p.Files {
				if f.Name == "bob.bam" {
					if f.Selection == nil || f.Selection.Root != library.PathID(libRoot) || f.Selection.Path != "bob_folder/bob.bam" || f.Selection.FileVersion == "" {
						t.Fatalf("expected desktop selection on bob.bam, got %+v", f.Selection)
					}
					foundBobSel = true
				}
				if f.Name == "cloud_bob.bam" {
					if f.Status != library.StatusOnlineOnly || f.Selection != nil {
						t.Fatalf("expected online_only without selection on cloud_bob.bam, got %+v", f)
					}
				}
			}
		}
	}
	if !foundBobSel {
		t.Fatalf("bob.bam not found in full desktop response: %+v", fullLib.People)
	}

	// Remote HTTP GET /api/next/library: check raw serialized response for ZERO embedded Unix/Windows paths
	// AND ZERO excluded files AND ZERO native-only wire keys!
	remoteBase, sessionCookie := enableAndLoginRemote(t, client, ts.URL)
	remoteResp, rawRemote := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{
		"Cookie": sessionCookie,
	})
	if remoteResp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /api/next/library: %d %s", remoteResp.StatusCode, rawRemote)
	}

	forbiddenInRemote := []string{
		unixHome,
		"private/sample.bam",
		strings.ReplaceAll(winHome, `\`, `\\`),
		winHome,
		`D:\\Family`,
		`D:\Family`,
		"/var/tmp",
		"/opt/custom",
		`C:\\Refs`,
		`C:\Refs`,
		`C:\\builds`,
		`C:\builds`,
		"sex_check.py",
		"excluded_secret.bam",
		`"note":`,
		`"location":`,
		`"folder":`,
		`"selection":`,
		`"online_only":`,
		`"ref_signature":`,
		`"companion_ids":`,
	}
	for _, forbidden := range forbiddenInRemote {
		if strings.Contains(rawRemote, forbidden) {
			t.Fatalf("remote HTTP /api/next/library leaked forbidden substring %q:\n%s", forbidden, rawRemote)
		}
	}
	// Clean safe metadata must still be present.
	if !strings.Contains(rawRemote, `"Bob Example"`) || !strings.Contains(rawRemote, `"Brother"`) || !strings.Contains(rawRemote, `"Female"`) {
		t.Fatalf("remote HTTP response dropped safe metadata:\n%s", rawRemote)
	}
}

// Finding 4 (P0): Unavailable registry (online-only or corrupt JSON) fails closed with HTTP 503 on remote.
func TestRemoteHTTPFailsClosedWhenRegistryUnavailable(t *testing.T) {
	t.Parallel()
	libRoot := realServerTempDir(t)
	wsDir := realServerTempDir(t)
	regPath := filepath.Join(wsDir, "server", "library.json")
	if err := os.MkdirAll(filepath.Join(libRoot, "alice"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(libRoot, "alice", "secret_alice.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(regPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(regPath, []byte(`{"revision":"r1","people":{},"visibility":{},"origins":{}}`), 0o644); err != nil {
		t.Fatal(err)
	}

	var regOnline atomic.Bool
	regOnline.Store(true)

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: regPath,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return regOnline.Load() && p == regPath, nil
		},
	})

	fastCrypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     wsDir,
		ConfigFilePath:   filepath.Join(wsDir, "config.toml"),
		SessionsFilePath: filepath.Join(wsDir, "remote-sessions.json"),
		RemoteBindHosts:  []string{"127.0.0.1"},
		PasswordCrypto:   &fastCrypto,
		DiscoverAddresses: func(extra []string) (DiscoveredRemoteAddresses, error) {
			return BuildRemoteAddresses(AddressDiscoveryInput{
				IPs:               []netip.Addr{netip.MustParseAddr("192.0.2.10")},
				HostName:          "example.test",
				ExtraAllowedHosts: extra,
			}), nil
		},
		NativeLibrary: libSvc,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	remoteBase, sessionCookie := enableAndLoginRemote(t, client, ts.URL)

	// 1. Online-only library.json -> remote fails closed with 503 and leaks zero filenames.
	r1, b1 := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": sessionCookie})
	if r1.StatusCode != http.StatusServiceUnavailable || strings.Contains(b1, "secret_alice.bam") {
		t.Fatalf("expected 503 fail-closed on online-only registry, got status=%d body=%s", r1.StatusCode, b1)
	}

	// 2. Corrupt JSON library.json -> remote also fails closed with 503.
	regOnline.Store(false)
	if err := os.WriteFile(regPath, []byte(`{corrupt`), 0o644); err != nil {
		t.Fatal(err)
	}
	r2, b2 := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{"Cookie": sessionCookie})
	if r2.StatusCode != http.StatusServiceUnavailable || strings.Contains(b2, "secret_alice.bam") {
		t.Fatalf("expected 503 fail-closed on corrupt registry, got status=%d body=%s", r2.StatusCode, b2)
	}
}

// Finding 5 (P1): Retrying a deferred root removal (alreadyPending=true, changed=false) applies
// authoritative roots to nativeLibrary; workspace move detaches nativeLibrary.
func TestDeferredRootRemovalRetryAndWorkspaceMove(t *testing.T) {
	t.Parallel()
	t.Run("DeferredRemovalRetryUpdatesNativeLibrary", func(t *testing.T) {
		root1 := realServerTempDir(t)
		root2 := realServerTempDir(t)
		if err := os.MkdirAll(filepath.Join(root1, "person1"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root1, "person1", "p1.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Join(root2, "person2"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(root2, "person2", "p2.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n"), 0o644); err != nil {
			t.Fatal(err)
		}

		// Mock upstream Python job server that reports busy initially, then idle.
		var upstreamBusy atomic.Bool
		upstreamBusy.Store(true)
		upSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if r.URL.Path == "/v1/jobs" {
				if upstreamBusy.Load() {
					_, _ = w.Write([]byte(`{"jobs":[{"id":"j1","status":"running"}]}`))
				} else {
					_, _ = w.Write([]byte(`{"jobs":[]}`))
				}
				return
			}
			_, _ = w.Write([]byte(`{}`))
		}))
		defer upSrv.Close()
		upURL, _ := url.Parse(upSrv.URL)

		wsDir := realServerTempDir(t)
		cfgPath := filepath.Join(wsDir, "config.toml")
		cfgContent := fmt.Sprintf("server_allowed_paths = [%q, %q]\n", root1, root2)
		if err := os.WriteFile(cfgPath, []byte(cfgContent), 0o644); err != nil {
			t.Fatal(err)
		}

		libSvc := library.NewService(library.Options{AllowedRoots: []string{root1, root2}})
		srv, err := New(Config{
			APIToken:       testDesktopToken,
			UpstreamURL:    upURL,
			UpstreamToken:  "up-secret",
			WorkspaceDir:   wsDir,
			ConfigFilePath: cfgPath,
			NativeLibrary:  libSvc,
			JobServerLifecycle: &JobServerLifecycle{
				Stop: func(context.Context) error { return nil },
				Start: func(context.Context) (*url.URL, string, bool, error) {
					return upURL, "up-secret-2", false, nil
				},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		ts, _ := startDesktopTestServer(t, srv)
		client := &http.Client{Timeout: 10 * time.Second}
		desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL}

		// 1. Remove root2 while upstream is busy -> config removes root2, restart DEFERRED!
		r1, d1 := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
			"path":     cfgPath,
			"target":   cfgPath,
			"action":   "remove",
			"expected": []string{root1, root2},
			"folder":   root2,
		}, desktopHeaders)
		if r1.StatusCode != http.StatusOK || d1["rootsRestartRequired"] != true {
			t.Fatalf("expected deferred removal with rootsRestartRequired=true, got %d %+v", r1.StatusCode, d1)
		}

		// 2. Upstream becomes idle; retry the same removal (now expected=[root1], folder=root2 -> changed=false, alreadyPending=true!).
		upstreamBusy.Store(false)
		r2, d2 := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
			"path":     cfgPath,
			"target":   cfgPath,
			"action":   "remove",
			"expected": []string{root1},
			"folder":   root2,
		}, desktopHeaders)
		if r2.StatusCode != http.StatusOK || d2["rootsRestartRequired"] != false {
			t.Fatalf("expected retry removal applied with rootsRestartRequired=false, got %d %+v", r2.StatusCode, d2)
		}

		// 3. Native GET /v1/library MUST no longer serve root2 (Person2)!
		rLib, bLib := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if rLib.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/library: %d %s", rLib.StatusCode, bLib)
		}
		var lib library.Library
		if err := json.Unmarshal([]byte(bLib), &lib); err != nil {
			t.Fatal(err)
		}
		if len(lib.People) != 1 || lib.People[0].Name != "Person1" {
			t.Fatalf("removed root2 must be revoked from nativeLibrary after retry apply, got %+v", lib.People)
		}
	})

	t.Run("WorkspaceMoveDetachesNativeLibrary", func(t *testing.T) {
		oldWS := realServerTempDir(t)
		newWS := realServerTempDir(t)
		libRoot := realServerTempDir(t)
		if err := os.MkdirAll(filepath.Join(libRoot, "old_person"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(libRoot, "old_person", "old.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\n"), 0o644); err != nil {
			t.Fatal(err)
		}

		libSvc := library.NewService(library.Options{AllowedRoots: []string{libRoot}})
		srv, err := New(Config{
			APIToken:       testDesktopToken,
			WorkspaceDir:   oldWS,
			ConfigFilePath: filepath.Join(oldWS, "config.toml"),
			NativeLibrary:  libSvc,
			WorkspaceMoveFunc: func(_ context.Context, _ WorkspaceMoveTarget, _ func(map[string]any)) (string, error) {
				return "", nil
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()

		ts, _ := startDesktopTestServer(t, srv)
		client := &http.Client{Timeout: 10 * time.Second}
		desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL}

		// Before move: native library serves Old Person.
		rBefore, bBefore := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if rBefore.StatusCode != http.StatusOK || !strings.Contains(bBefore, "Old Person") {
			t.Fatalf("expected Old Person before move, got %d %s", rBefore.StatusCode, bBefore)
		}

		// Perform workspace move.
		moveResp, moveBody := doJSONString(t, client, http.MethodPost, ts.URL+"/api/workspace-location/move", map[string]any{
			"folder": newWS,
		}, desktopHeaders)
		if moveResp.StatusCode != http.StatusOK || !strings.Contains(moveBody, `"type":"complete"`) {
			t.Fatalf("workspace move failed: %d %s", moveResp.StatusCode, moveBody)
		}

		// After move: old nativeLibrary MUST be detached (falls through to proxy -> 503 with no upstream, never Old Person!).
		rAfter, bAfter := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if rAfter.StatusCode != http.StatusServiceUnavailable || strings.Contains(bAfter, "Old Person") {
			t.Fatalf("expected detached nativeLibrary (503, no Old Person) after workspace move, got %d %s", rAfter.StatusCode, bAfter)
		}
	})
}

// Finding 9 (P1): Representation ETag is distinct from pre-enrichment mutation Version:
// adding a .bai sidecar changes the HTTP ETag (no stale 304!) while keeping lib.Version unchanged.
func TestRepresentationETagDistinctFromMutationVersion(t *testing.T) {
	t.Parallel()
	libRoot := realServerTempDir(t)
	pdir := filepath.Join(libRoot, "ivan")
	bamPath := filepath.Join(pdir, "sample.bam")
	if err := os.MkdirAll(pdir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(bamPath, buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{AllowedRoots: []string{libRoot}})
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		WorkspaceDir:  realServerTempDir(t),
		NativeLibrary: libSvc,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second}
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	r1, b1 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	if r1.StatusCode != http.StatusOK {
		t.Fatalf("initial GET: %d %s", r1.StatusCode, b1)
	}
	etag1 := r1.Header.Get("ETag")
	var lib1 library.Library
	if err := json.Unmarshal([]byte(b1), &lib1); err != nil {
		t.Fatal(err)
	}
	if lib1.People[0].Files[0].Readiness == nil || lib1.People[0].Files[0].Readiness.Index != "missing" {
		t.Fatalf("expected missing index initially, got %+v", lib1.People[0].Files[0].Readiness)
	}

	// Add fresh .bai sidecar (changes readiness.index -> "present", does NOT change BAM's pre-enrichment fields or stamp!).
	baiPath := bamPath + ".bai"
	if err := os.WriteFile(baiPath, []byte("BAI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(3 * time.Second)
	_ = os.Chtimes(baiPath, future, future)
	_ = os.Chtimes(pdir, future, future)

	// Request with If-None-Match: etag1 MUST return 200 OK (new ETag), NOT stale 304!
	r2, b2 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"If-None-Match":     etag1,
	})
	if r2.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 OK after .bai added (ETag must change), got %d", r2.StatusCode)
	}
	etag2 := r2.Header.Get("ETag")
	if etag2 == "" || etag2 == etag1 {
		t.Fatalf("expected distinct representation ETag after .bai added: etag1=%q etag2=%q", etag1, etag2)
	}
	var lib2 library.Library
	if err := json.Unmarshal([]byte(b2), &lib2); err != nil {
		t.Fatal(err)
	}
	if lib2.People[0].Files[0].Readiness == nil || lib2.People[0].Files[0].Readiness.Index != "present" {
		t.Fatalf("expected present index after .bai added, got %+v", lib2.People[0].Files[0].Readiness)
	}
	if lib2.Version != lib1.Version {
		t.Fatalf("pre-enrichment mutation Version must stay stable across index-only enrichment change: v1=%s v2=%s", lib1.Version, lib2.Version)
	}
}
