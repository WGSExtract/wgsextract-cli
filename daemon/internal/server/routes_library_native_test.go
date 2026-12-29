package server

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func buildServerTestBGZF(t *testing.T, payload []byte) []byte {
	t.Helper()
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	gz.Header.Extra = []byte{'B', 'C', 2, 0, 0, 0}
	if _, err := gz.Write(payload); err != nil {
		t.Fatalf("gzip write: %v", err)
	}
	if err := gz.Close(); err != nil {
		t.Fatalf("gzip close: %v", err)
	}
	block := buf.Bytes()
	binary.LittleEndian.PutUint16(block[16:18], uint16(len(block)-1))
	eof := []byte{
		0x1f, 0x8b, 0x08, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff,
		0x06, 0x00, 0x42, 0x43, 0x02, 0x00, 0x1b, 0x00, 0x03, 0x00,
		0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	}
	return append(block, eof...)
}

func buildServerTestBAM(t *testing.T, samText string) []byte {
	t.Helper()
	var raw bytes.Buffer
	raw.WriteString("BAM\x01")
	_ = binary.Write(&raw, binary.LittleEndian, int32(len(samText)))
	raw.WriteString(samText)
	_ = binary.Write(&raw, binary.LittleEndian, int32(0))
	return buildServerTestBGZF(t, raw.Bytes())
}

func realServerTempDir(t *testing.T) string {
	t.Helper()
	d := t.TempDir()
	if real, err := filepath.EvalSymlinks(d); err == nil {
		return real
	}
	return d
}

func TestNativeLibraryRoutesDesktopRemoteRedactionAndETag(t *testing.T) {
	t.Parallel()
	libRoot := realServerTempDir(t)
	aliceDir := filepath.Join(libRoot, "alice_secret_host_folder")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	hiddenPath := filepath.Join(aliceDir, "secret_unlisted.vcf.gz")

	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(bamPath, buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(hiddenPath, buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	cfgTOML := `
alignment = "alice.bam"

[entry]
name = "Alice Example"
note = "Family WGS"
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
	if err := os.WriteFile(filepath.Join(aliceDir, library.GenomeConfigFileName), []byte(cfgTOML), 0o644); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots:  []string{libRoot},
		MyGenomesRoot: libRoot,
	})

	wsDir := t.TempDir()
	cfgPath := filepath.Join(wsDir, "config.toml")
	sessionsPath := filepath.Join(wsDir, "remote-sessions.json")
	fastCrypto := fastTestPasswordCrypto()

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     wsDir,
		ConfigFilePath:   cfgPath,
		SessionsFilePath: sessionsPath,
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

	ts, desktopPort := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	desktopHeaders := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Desktop GET /v1/library (summary): omits location and unlisted, returns ETag.
	resp, rawSummary := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, desktopHeaders)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/library: status=%d body=%s", resp.StatusCode, rawSummary)
	}
	summaryETag := resp.Header.Get("ETag")
	if summaryETag == "" || resp.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("unexpected headers: etag=%q cc=%q", summaryETag, resp.Header.Get("Cache-Control"))
	}
	var summaryLib library.Library
	if err := json.Unmarshal([]byte(rawSummary), &summaryLib); err != nil {
		t.Fatalf("unmarshal summary: %v", err)
	}
	if len(summaryLib.People) != 1 || summaryLib.People[0].Name != "Alice Example" || len(summaryLib.Unlisted) != 0 {
		t.Fatalf("unexpected summary library: %+v", summaryLib)
	}
	if summaryLib.People[0].Location != "" || summaryLib.People[0].Files[0].Location != "" {
		t.Fatalf("summary /v1/library must omit absolute locations: %+v", summaryLib.People[0])
	}

	// 2. Conditional GET /v1/library with If-None-Match -> 304 Not Modified.
	resp304, body304 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"If-None-Match":     summaryETag,
	})
	if resp304.StatusCode != http.StatusNotModified || body304 != "" {
		t.Fatalf("expected 304 Not Modified, got status=%d body=%q", resp304.StatusCode, body304)
	}

	// 3. Desktop GET /v1/library?include_unlisted=1: includes unlisted, location, generation, distinct ETag.
	respU, rawFull := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?include_unlisted=1", nil, desktopHeaders)
	if respU.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/library?include_unlisted=1: status=%d body=%s", respU.StatusCode, rawFull)
	}
	fullETag := respU.Header.Get("ETag")
	if fullETag == "" || fullETag == summaryETag {
		t.Fatalf("expected distinct ETag for include_unlisted=1: summary=%q full=%q", summaryETag, fullETag)
	}
	var fullLib library.Library
	if err := json.Unmarshal([]byte(rawFull), &fullLib); err != nil {
		t.Fatalf("unmarshal full: %v", err)
	}
	if len(fullLib.Unlisted) != 1 || fullLib.Unlisted[0].Name != "secret_unlisted.vcf.gz" {
		t.Fatalf("expected unlisted file in include_unlisted=1, got %+v", fullLib.Unlisted)
	}
	if fullLib.People[0].Location == "" || fullLib.People[0].Files[0].Location == "" || fullLib.People[0].Files[0].Generation == "" {
		t.Fatalf("expected location and generation in include_unlisted=1, got %+v", fullLib.People[0])
	}

	// 4. Invalid query on /v1/library -> 400 usage; query on /api/next/library -> 400 usage.
	if respBad, _ := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library?foo=bar", nil, desktopHeaders); respBad.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for bad /v1/library query, got %d", respBad.StatusCode)
	}
	if respBadNext, _ := doJSONString(t, client, http.MethodGet, ts.URL+"/api/next/library?include_unlisted=1", nil, desktopHeaders); respBadNext.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for query on /api/next/library, got %d", respBadNext.StatusCode)
	}

	// 5. Enable remote access, log in, and verify strict remote path redaction on GET /api/next/library.
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "remote-secret-123"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable remote failed: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	if remotePort <= 0 || remotePort == desktopPort {
		t.Fatalf("unexpected remotePort=%d desktopPort=%d", remotePort, desktopPort)
	}
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", remotePort)

	loginResp, loginData := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "remote-secret-123"},
		map[string]string{"Origin": remoteBase},
	)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login failed: %d %+v", loginResp.StatusCode, loginData)
	}
	var sessionCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}
	if sessionCookie == "" {
		t.Fatal("missing remote session cookie")
	}

	remoteResp, rawRemote := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{
		"Cookie": sessionCookie,
	})
	if remoteResp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /api/next/library failed: status=%d body=%s", remoteResp.StatusCode, rawRemote)
	}
	remoteETag := remoteResp.Header.Get("ETag")
	if remoteETag == "" || remoteETag == summaryETag || !strings.HasSuffix(remoteETag, `-r"`) {
		t.Fatalf("expected remote -r ETag, got %q", remoteETag)
	}

	// STRICT REDACTION ASSERTION: zero raw host paths anywhere in serialized remote JSON!
	canonRoot, _ := confined.CanonicalRoot(libRoot)
	for _, forbidden := range []string{
		libRoot,
		canonRoot,
		"alice_secret_host_folder",
		bamPath,
		`"location":`,
		`"folder":`,
		"secret_unlisted.vcf.gz",
	} {
		if strings.Contains(rawRemote, forbidden) {
			t.Fatalf("remote /api/next/library leaked raw host path/field %q:\n%s", forbidden, rawRemote)
		}
	}
	var remoteLib library.Library
	if err := json.Unmarshal([]byte(rawRemote), &remoteLib); err != nil {
		t.Fatalf("unmarshal remote: %v", err)
	}
	if len(remoteLib.People) != 1 || remoteLib.People[0].Name != "Alice Example" || remoteLib.People[0].Relationship != "Sister" {
		t.Fatalf("unexpected remote display metadata: %+v", remoteLib.People)
	}
	if len(remoteLib.People[0].Files) != 1 || remoteLib.People[0].Files[0].Build != "hg38" {
		t.Fatalf("unexpected remote file metadata: %+v", remoteLib.People[0].Files)
	}

	// Remote ETag 304 check.
	remote304, _ := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, map[string]string{
		"Cookie":        sessionCookie,
		"If-None-Match": remoteETag,
	})
	if remote304.StatusCode != http.StatusNotModified {
		t.Fatalf("expected 304 on remote /api/next/library, got %d", remote304.StatusCode)
	}

	// Remote listener MUST refuse /v1/library.
	if remoteV1, _ := doJSONString(t, client, http.MethodGet, remoteBase+"/v1/library", nil, map[string]string{"Cookie": sessionCookie}); remoteV1.StatusCode != http.StatusUnauthorized && remoteV1.StatusCode != http.StatusForbidden {
		t.Fatalf("expected remote /v1/library refused, got %d", remoteV1.StatusCode)
	}
}

func TestNativeLibraryInvalidationOnAllowedRootsAndJobCompletion(t *testing.T) {
	t.Parallel()
	root1 := t.TempDir()
	root2 := t.TempDir()
	canonRoot1, _ := confined.CanonicalRoot(root1)
	canonRoot2, _ := confined.CanonicalRoot(root2)

	if err := os.MkdirAll(filepath.Join(root1, "person1"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root1, "person1", "p1.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(root2, "person2"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root2, "person2", "p2.bam"), buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Prepare NativeJobManager with a fake worker that writes a new VCF into root1/person1.
	generatedVCF := filepath.Join(root1, "person1", "job_output.vcf.gz")
	vcfBytes := buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
	spawner := &serverFakeSpawner{
		handler: func(_ jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				_ = os.WriteFile(generatedVCF, vcfBytes, 0o644)
				_, _ = stdout.Write([]byte(`{"event":"result","result":{"status":"ok","exit_code":0,"outputs":[{"path":"job_output.vcf.gz","exists":true}]}}` + "\n"))
				return 0
			})
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:          t.TempDir(),
		DesktopDataDir:    t.TempDir(),
		ServerActivityDir: t.TempDir(),
		Allowed:           []string{canonRoot1, canonRoot2},
		Spawner:           spawner,
	}))
	if err != nil {
		t.Fatalf("jobs.NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	wsDir := t.TempDir()
	cfgPath := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("server_allowed_paths = [\""+filepath.ToSlash(canonRoot1)+"\"]\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{AllowedRoots: []string{canonRoot1}})
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     wsDir,
		ConfigFilePath:   cfgPath,
		NativeJobManager: mgr,
		NativeLibrary:    libSvc,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second}
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Initial GET /v1/library sees only Person1 (1 file).
	r1, b1 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	if r1.StatusCode != http.StatusOK {
		t.Fatalf("initial /v1/library: %d %s", r1.StatusCode, b1)
	}
	var lib1 library.Library
	_ = json.Unmarshal([]byte(b1), &lib1)
	if len(lib1.People) != 1 || len(lib1.People[0].Files) != 1 {
		t.Fatalf("expected 1 person with 1 file initially, got %+v", lib1.People)
	}
	etag1 := r1.Header.Get("ETag")

	// 2. Run a job that writes job_output.vcf.gz into root1/person1 and completes -> cache invalidates immediately!
	snap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "call/small",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": filepath.Join(root1, "person1", "p1.bam")},
	})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	doneSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil || doneSnap.Status() != jobs.StatusSucceeded {
		t.Fatalf("job did not succeed: snap=%+v err=%v", doneSnap, err)
	}

	r2, b2 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	if r2.StatusCode != http.StatusOK {
		t.Fatalf("post-job /v1/library: %d %s", r2.StatusCode, b2)
	}
	var lib2 library.Library
	_ = json.Unmarshal([]byte(b2), &lib2)
	if len(lib2.People) != 1 || len(lib2.People[0].Files) != 2 {
		t.Fatalf("expected 2 files immediately after job completion, got %+v", lib2.People)
	}
	if r2.Header.Get("ETag") == etag1 {
		t.Fatal("expected new ETag immediately after job completion")
	}

	// 3. Add root2 via POST /api/next/settings/allowed-roots -> NativeLibrary updates roots & invalidates immediately!
	realTarget, _ := auth.RealPathAllowingMissing(cfgPath)
	respAdd, bodyAdd := doJSONString(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":                   cfgPath,
		"target":                 realTarget,
		"action":                 "add",
		"expected":               []string{filepath.ToSlash(canonRoot1)},
		"folder":                 root2,
		"confirmedCanonicalPath": canonRoot2,
	}, map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"Origin":            ts.URL,
	})
	if respAdd.StatusCode != http.StatusOK {
		t.Fatalf("allowed-roots add failed: %d %s", respAdd.StatusCode, bodyAdd)
	}
	var added folderPermissionsResponse
	if err := json.Unmarshal([]byte(bodyAdd), &added); err != nil {
		t.Fatal(err)
	}
	if want := []string{filepath.ToSlash(canonRoot1), canonRoot2}; !slices.Equal(added.AllowedRoots, want) {
		t.Fatalf("allowed roots after add = %q, want %q", added.AllowedRoots, want)
	}

	r3, b3 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	if r3.StatusCode != http.StatusOK {
		t.Fatalf("post-roots /v1/library: %d %s", r3.StatusCode, b3)
	}
	var lib3 library.Library
	_ = json.Unmarshal([]byte(b3), &lib3)
	if len(lib3.People) != 2 {
		t.Fatalf("expected 2 people immediately after adding root2, got %+v", lib3.People)
	}
	// Echo the returned roots exactly as the desktop does. On Windows the
	// original root uses forward slashes and the newly added one uses backslashes.
	respNoop, bodyNoop := doJSONString(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path": cfgPath, "target": realTarget, "action": "add", "expected": added.AllowedRoots,
		"folder": canonRoot2, "confirmedCanonicalPath": canonRoot2, "accessOnly": true,
	}, headers)
	if respNoop.StatusCode != http.StatusOK {
		t.Fatalf("duplicate root: %d %s", respNoop.StatusCode, bodyNoop)
	}
	r4, b4 := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	var lib4 library.Library
	if err := json.Unmarshal([]byte(b4), &lib4); err != nil {
		t.Fatal(err)
	}
	if r4.StatusCode != http.StatusOK || len(lib4.People) != 2 {
		t.Fatalf("duplicate root changed live accessOnly: %d %s", r4.StatusCode, b4)
	}
}

func TestPhase1ProxyIntactWhenNativeLibraryUnset(t *testing.T) {
	t.Parallel()
	var upstreamHits int
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/library" {
			upstreamHits++
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"people":[],"unassigned":[],"unlisted":[],"truncated":false,"version":"proxy-ok"}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	srv, err := New(Config{
		APIToken:      testDesktopToken,
		UpstreamURL:   upURL,
		UpstreamToken: "upstream-tok",
		// NativeLibrary intentionally nil!
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 5 * time.Second}
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, body := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library", nil, headers)
	if resp.StatusCode != http.StatusOK || !strings.Contains(body, `"proxy-ok"`) {
		t.Fatalf("expected Phase 1 proxy on /v1/library when NativeLibrary is nil, got %d %s", resp.StatusCode, body)
	}
	resp2, body2 := doJSONString(t, client, http.MethodGet, ts.URL+"/api/next/library", nil, headers)
	if resp2.StatusCode != http.StatusOK || !strings.Contains(body2, `"proxy-ok"`) {
		t.Fatalf("expected Phase 1 proxy on /api/next/library when NativeLibrary is nil, got %d %s", resp2.StatusCode, body2)
	}
	if upstreamHits != 2 {
		t.Fatalf("expected 2 upstream proxy hits, got %d", upstreamHits)
	}
}
