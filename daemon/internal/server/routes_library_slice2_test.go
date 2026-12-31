package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func setupNativeLibraryHTTPServer(t *testing.T, allowDestructive bool) (*Server, *http.Client, string, string, string, string, string) {
	t.Helper()
	return setupNativeLibraryHTTPServerWithProbe(t, allowDestructive, nil)
}

func setupNativeLibraryHTTPServerWithProbe(t *testing.T, allowDestructive bool, probe func(context.Context, string) (bool, error)) (*Server, *http.Client, string, string, string, string, string) {
	t.Helper()
	base := realServerTempDir(t)
	libRoot := filepath.Join(base, "genomes")
	wsDir := filepath.Join(base, "workspace")
	if err := os.MkdirAll(libRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(wsDir, "server"), 0o700); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots:     []string{libRoot},
		MyGenomesRoot:    libRoot,
		RegistryPath:     filepath.Join(wsDir, "server", "library.json"),
		AllowDestructive: allowDestructive,
		IsOnlineOnlyPath: probe,
	})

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
		AllowDestructive: allowDestructive,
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
		t.Fatalf("server.New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })

	ts, _ := startDesktopTestServer(t, srv)
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}

	// Enable remote access and sign in to obtain a valid remote session cookie.
	enableResp, enableData := doJSON(t, client, http.MethodPost, ts.URL+"/api/remote-access/config",
		map[string]any{"action": "enable", "password": "correct horse battery staple"},
		map[string]string{auth.APITokenHeader: testDesktopToken, "Origin": ts.URL},
	)
	if enableResp.StatusCode != http.StatusOK {
		t.Fatalf("enable remote access: %d %+v", enableResp.StatusCode, enableData)
	}
	remotePort := int(enableData["remotePort"].(float64))
	remoteBase := fmt.Sprintf("http://127.0.0.1:%d", remotePort)
	loginResp, loginData := doJSON(t, client, http.MethodPost, remoteBase+"/api/remote-access/login",
		map[string]any{"password": "correct horse battery staple"},
		map[string]string{"Origin": remoteBase},
	)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login: %d %+v", loginResp.StatusCode, loginData)
	}
	var remoteCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			remoteCookie = c.Name + "=" + c.Value
		}
	}
	if remoteCookie == "" {
		t.Fatal("missing remote session cookie")
	}

	return srv, client, ts.URL, remoteBase, remoteCookie, libRoot, wsDir
}

func TestNativeLibraryOwnershipLimitHTTP(t *testing.T) {
	_, client, desktopBase, _, _, root, _ := setupNativeLibraryHTTPServer(t, false)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}
	file := filepath.Join(root, "sample.fastq")
	if err := os.WriteFile(file, []byte("@sample\nACGT\n+\nIIII\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(root, "Original")
	if err := os.Mkdir(dest, 0o700); err != nil {
		t.Fatal(err)
	}
	cfg := filepath.Join(dest, library.GenomeConfigFileName)
	if err := os.WriteFile(cfg, make([]byte, library.MaxCatalogBytes+1), 0o600); err != nil {
		t.Fatal(err)
	}
	deep := root
	for range library.MaxDepth + 1 {
		deep = filepath.Join(deep, "d")
	}
	if err := os.MkdirAll(deep, 0o700); err != nil {
		t.Fatal(err)
	}
	_, raw := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/library?include_unlisted=1", nil, headers)
	var lib library.Library
	if err := json.Unmarshal([]byte(raw), &lib); err != nil || !lib.Truncated {
		t.Fatalf("expected a truncated listing: %s", raw)
	}
	resp, raw := doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/files/"+library.PathID(file)+"/person",
		map[string]any{"person_id": library.PathID(dest), "version": lib.Version}, headers)
	var problem struct {
		Error struct{ Code, Reason, Path string }
	}
	if err := json.Unmarshal([]byte(raw), &problem); err != nil || resp.StatusCode != http.StatusConflict ||
		problem.Error.Code != "library_truncated" || problem.Error.Reason != "limit" || problem.Error.Path != cfg {
		t.Fatalf("expected ownership limit and folder, got %d: %s", resp.StatusCode, raw)
	}
	if info, err := os.Stat(cfg); err != nil || info.Size() != library.MaxCatalogBytes+1 {
		t.Fatalf("changed a catalog despite an incomplete ownership check: %v", err)
	}
}

func TestNativeLibrarySlice2MutationsBrowseDisksAndDeleteHTTP(t *testing.T) {
	t.Parallel()
	_, client, desktopBase, remoteBase, remoteCookie, libRoot, _ := setupNativeLibraryHTTPServer(t, true)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	remoteHdr := map[string]string{"Cookie": remoteCookie}

	// Seed a loose BAM and a generated VCF inside libRoot/inbox.
	inbox := filepath.Join(libRoot, "inbox")
	if err := os.MkdirAll(inbox, 0o755); err != nil {
		t.Fatal(err)
	}
	labBAM := filepath.Join(inbox, "sample.bam")
	genVCF := filepath.Join(inbox, "sample_called.vcf.gz")
	genTBI := genVCF + ".tbi"
	if err := os.WriteFile(labBAM, buildServerTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(genVCF, buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(genTBI, []byte("TBI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}

	// 1. Desktop GET /v1/disks returns deduplicated local disk.
	resp, raw := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/disks", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/disks: %d %s", resp.StatusCode, raw)
	}
	var disksOut library.LibraryDisks
	if err := json.Unmarshal([]byte(raw), &disksOut); err != nil {
		t.Fatal(err)
	}
	if len(disksOut.Disks) != 1 || disksOut.Disks[0].TotalBytes <= 0 {
		t.Fatalf("unexpected /v1/disks output: %+v", disksOut)
	}

	// 2. Desktop GET /v1/browse (roots -> inbox) and GET /v1/browse?picker=1 work natively without Python upstream!
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/browse", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/browse: %d %s", resp.StatusCode, raw)
	}
	var rootsOut library.LibraryBrowse
	if err := json.Unmarshal([]byte(raw), &rootsOut); err != nil || len(rootsOut.Entries) != 1 {
		t.Fatalf("unexpected /v1/browse roots: %s (%v)", raw, err)
	}
	rootID := rootsOut.Entries[0].Root

	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/browse?root="+rootID+"&path=inbox", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/browse inbox: %d %s", resp.StatusCode, raw)
	}
	var inboxOut library.LibraryBrowse
	if err := json.Unmarshal([]byte(raw), &inboxOut); err != nil {
		t.Fatal(err)
	}
	var bamEntry, vcfEntry *library.BrowseEntry
	for i := range inboxOut.Entries {
		e := &inboxOut.Entries[i]
		if e.Name == "sample.bam" {
			bamEntry = e
		}
		if e.Name == "sample_called.vcf.gz" {
			vcfEntry = e
		}
	}
	if bamEntry == nil || vcfEntry == nil || bamEntry.FileVersion == "" || vcfEntry.FileVersion == "" {
		t.Fatalf("missing browse entries: %+v", inboxOut.Entries)
	}

	// Native picker mode (?picker=1) resolves absolute paths without upstream.
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/browse?picker=1&root="+rootID+"&path=inbox&files=all", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/browse?picker=1: %d %s", resp.StatusCode, raw)
	}
	var pickerOut struct {
		Entries []browseEntry `json:"entries"`
		Folder  string        `json:"folder"`
	}
	if err := json.Unmarshal([]byte(raw), &pickerOut); err != nil {
		t.Fatal(err)
	}
	if pickerOut.Folder != inbox || len(pickerOut.Entries) < 2 || pickerOut.Entries[0].Absolute == "" {
		t.Fatalf("unexpected picker output: %+v", pickerOut)
	}

	// Traversal on /v1/browse -> 403 path_not_allowed.
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/browse?root="+rootID+"&path=../outside", nil, desktopHdr)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 on traversal browse, got %d %s", resp.StatusCode, raw)
	}

	// 3. Initial GET /v1/library to obtain version + ETag.
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/library?include_unlisted=1", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/library: %d %s", resp.StatusCode, raw)
	}
	initialETag := resp.Header.Get("ETag")
	var lib0 library.Library
	if err := json.Unmarshal([]byte(raw), &lib0); err != nil {
		t.Fatal(err)
	}

	// 4. POST /v1/library/people -> create person; stale version -> 409 library_changed.
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/people", map[string]any{
		"version":      lib0.Version,
		"name":         "Ada Lovelace",
		"note":         "Initial WGS",
		"relationship": "Self",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/library/people: %d %s", resp.StatusCode, raw)
	}
	var created library.LibraryPersonCreated
	if err := json.Unmarshal([]byte(raw), &created); err != nil {
		t.Fatal(err)
	}

	// Cache invalidated immediately: GET /v1/library with old ETag returns 200 (not 304) with updated person.
	etagHdr := map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"If-None-Match":     initialETag,
	}
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/library?include_unlisted=1", nil, etagHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 after mutation cache invalidation, got %d", resp.StatusCode)
	}

	// Stale version returns 409 library_changed.
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/people", map[string]any{
		"version": lib0.Version,
		"name":    "Stale",
	}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 library_changed, got %d %s", resp.StatusCode, raw)
	}
	var errEnvelope struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal([]byte(raw), &errEnvelope); err != nil || errEnvelope.Error.Code != "library_changed" {
		t.Fatalf("expected code=library_changed, got %s", raw)
	}

	// 5. PATCH /v1/library/people/{id} updates name and first_tested.
	resp, raw = doJSONString(t, client, http.MethodPatch, desktopBase+"/v1/library/people/"+created.PersonID, map[string]any{
		"version":      created.Version,
		"name":         "Ada King",
		"first_tested": "2024-01-15",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("PATCH /v1/library/people/{id}: %d %s", resp.StatusCode, raw)
	}
	var rev library.LibraryRevision
	if err := json.Unmarshal([]byte(raw), &rev); err != nil {
		t.Fatal(err)
	}

	// 6. POST /v1/library/register for BAM (lab) and VCF (mark generated).
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/register", map[string]any{
		"version":      rev.Version,
		"file_version": bamEntry.FileVersion,
		"root":         bamEntry.Root,
		"path":         bamEntry.Path,
		"person_id":    created.PersonID,
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/library/register BAM: %d %s", resp.StatusCode, raw)
	}
	var regBAM library.LibraryRegistration
	if err := json.Unmarshal([]byte(raw), &regBAM); err != nil {
		t.Fatal(err)
	}

	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/register", map[string]any{
		"version":      regBAM.Version,
		"file_version": vcfEntry.FileVersion,
		"root":         vcfEntry.Root,
		"path":         vcfEntry.Path,
		"person_id":    created.PersonID,
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/library/register VCF: %d %s", resp.StatusCode, raw)
	}
	var regVCF library.LibraryRegistration
	if err := json.Unmarshal([]byte(raw), &regVCF); err != nil {
		t.Fatal(err)
	}

	// Mark VCF origin = generated via POST /v1/library/files/{id}/origin.
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/files/"+regVCF.FileID+"/origin", map[string]any{
		"version": regVCF.Version,
		"origin":  "generated",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/library/files/{id}/origin: %d %s", resp.StatusCode, raw)
	}
	if err := json.Unmarshal([]byte(raw), &rev); err != nil {
		t.Fatal(err)
	}

	// 7. POST /v1/library/outputs/delete refuses lab original with 403 lab_file_protected!
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/outputs/delete", map[string]any{
		"version":   rev.Version,
		"confirmed": true,
		"file_ids":  []string{regBAM.FileID},
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 lab_file_protected on lab BAM, got %d %s", resp.StatusCode, raw)
	}
	if err := json.Unmarshal([]byte(raw), &errEnvelope); err != nil || errEnvelope.Error.Code != "lab_file_protected" {
		t.Fatalf("expected lab_file_protected, got %s", raw)
	}

	// 8. Preview removable outputs, then POST /api/next/library/outputs/delete with the reviewed plan token
	// unlinks generated VCF + reviewed .tbi sidecar!
	resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/library/people/"+created.PersonID+"/removable-outputs", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET removable-outputs: %d %s", resp.StatusCode, raw)
	}
	var preview library.LibraryRemovableOutputs
	if err := json.Unmarshal([]byte(raw), &preview); err != nil {
		t.Fatal(err)
	}
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/api/next/library/outputs/delete", map[string]any{
		"version":   preview.Version,
		"confirmed": true,
		"person_id": created.PersonID,
		"file_ids":  []string{regVCF.FileID},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/library/outputs/delete: %d %s", resp.StatusCode, raw)
	}
	var delOut library.DeleteOutputsResult
	if err := json.Unmarshal([]byte(raw), &delOut); err != nil {
		t.Fatal(err)
	}
	if len(delOut.Deleted) != 2 {
		t.Fatalf("expected 2 deleted files (vcf + tbi), got %+v", delOut)
	}
	if _, err := os.Stat(genVCF); !os.IsNotExist(err) {
		t.Fatalf("expected genVCF removed, err=%v", err)
	}
	if _, err := os.Stat(genTBI); !os.IsNotExist(err) {
		t.Fatalf("expected genTBI removed, err=%v", err)
	}
	if _, err := os.Stat(labBAM); err != nil {
		t.Fatalf("lab BAM must remain intact: %v", err)
	}

	// 9. DELETE /v1/library/people/{id} removes person cleanly.
	resp, raw = doJSONString(t, client, http.MethodDelete, desktopBase+"/v1/library/people/"+created.PersonID, map[string]any{
		"version":   delOut.Version,
		"confirmed": true,
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("DELETE /v1/library/people/{id}: %d %s", resp.StatusCode, raw)
	}

	// 10. Remote session MUST be refused (403) on ALL desktop-only browse, disks, mutation, and delete routes!
	remoteRefusalCases := []struct {
		method string
		path   string
		body   any
	}{
		{http.MethodGet, "/v1/browse", nil},
		{http.MethodGet, "/v1/disks", nil},
		{http.MethodPost, "/v1/library/people", map[string]any{"version": delOut.Version, "name": "Remote"}},
		{http.MethodPost, "/v1/library/register", map[string]any{"version": delOut.Version, "file_version": bamEntry.FileVersion, "root": rootID, "path": "inbox/sample.bam", "name": "R"}},
		{http.MethodPost, "/v1/library/outputs/delete", map[string]any{"version": delOut.Version, "confirmed": true, "file_ids": []string{regBAM.FileID}}},
		{http.MethodPost, "/api/next/library/outputs/delete", map[string]any{"version": delOut.Version, "confirmed": true, "file_ids": []string{regBAM.FileID}}},
	}
	for _, tc := range remoteRefusalCases {
		r, rbody := doJSONString(t, client, tc.method, remoteBase+tc.path, tc.body, remoteHdr)
		if r.StatusCode != http.StatusForbidden {
			t.Fatalf("remote %s %s: expected 403, got %d %s", tc.method, tc.path, r.StatusCode, rbody)
		}
	}

	// Remote session CAN still read redacted GET /api/next/library (200).
	r, rbody := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, remoteHdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /api/next/library: expected 200, got %d %s", r.StatusCode, rbody)
	}
}

func TestNativeLibraryRemovePersonWithDeleteOutputsAndSymlinkRefusalHTTP(t *testing.T) {
	t.Parallel()
	_, client, desktopBase, _, _, libRoot, _ := setupNativeLibraryHTTPServer(t, true)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	bobDir := filepath.Join(libRoot, "Bob")
	genVCF := filepath.Join(bobDir, "wgse", "bob_var.vcf.gz")
	if err := os.MkdirAll(filepath.Dir(genVCF), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(genVCF, buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bobDir, library.GenomeConfigFileName), []byte(`
[entry]
name = "Bob"
kind = "genome"

[[files]]
path = "wgse/bob_var.vcf.gz"
role = "vcf"
origin = "generated"
`), 0o600); err != nil {
		t.Fatal(err)
	}

	bobID := library.PathID(bobDir)
	genID := library.PathID(genVCF)

	// Preview removable outputs -> get version bound to exact sidecar stamps.
	resp, raw := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/library/people/"+bobID+"/removable-outputs", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET removable-outputs: %d %s", resp.StatusCode, raw)
	}
	var preview library.LibraryRemovableOutputs
	if err := json.Unmarshal([]byte(raw), &preview); err != nil {
		t.Fatal(err)
	}
	if !preview.DestructiveAllowed || len(preview.Files) != 1 || preview.Files[0].ID != genID {
		t.Fatalf("unexpected preview: %+v", preview)
	}

	// Remove person + delete confirmed generated output via POST /v1/library/people/{id}/remove.
	resp, raw = doJSONString(t, client, http.MethodPost, desktopBase+"/v1/library/people/"+bobID+"/remove", map[string]any{
		"version":         preview.Version,
		"confirmed":       true,
		"delete_outputs":  true,
		"delete_file_ids": []string{genID},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/library/people/{id}/remove: %d %s", resp.StatusCode, raw)
	}
	var rmOut library.LibraryPersonRemoved
	if err := json.Unmarshal([]byte(raw), &rmOut); err != nil {
		t.Fatal(err)
	}
	if len(rmOut.Deleted) != 1 || rmOut.Deleted[0] != genVCF {
		t.Fatalf("unexpected deleted list: %+v", rmOut)
	}
	if _, err := os.Stat(genVCF); !os.IsNotExist(err) {
		t.Fatalf("expected genVCF unlinked, err=%v", err)
	}

	// On Unix, also verify browsing a symlink directory returns 403 path_not_allowed over HTTP.
	if runtime.GOOS != "windows" {
		outside := realServerTempDir(t)
		if err := os.Symlink(outside, filepath.Join(libRoot, "sym_escape")); err != nil {
			t.Fatal(err)
		}
		resp, raw = doJSONString(t, client, http.MethodGet, desktopBase+"/v1/browse?root="+library.PathID(libRoot)+"&path=sym_escape", nil, desktopHdr)
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("expected 403 path_not_allowed on symlink browse, got %d %s", resp.StatusCode, raw)
		}
	}
}

func TestNativeLibraryPartialDeletionHTTP(t *testing.T) {
	for _, route := range []string{"remove", "delete", "next"} {
		t.Run(route, func(t *testing.T) {
			// Make the catalog unavailable only after the real unlink has succeeded.
			probe := func(_ context.Context, path string) (bool, error) {
				if filepath.Base(path) != library.GenomeConfigFileName {
					return false, nil
				}
				_, err := os.Stat(filepath.Join(filepath.Dir(path), "wgse", "output.vcf"))
				return os.IsNotExist(err), nil
			}
			_, client, desktop, remote, cookie, root, _ := setupNativeLibraryHTTPServerWithProbe(t, true, probe)
			folder := filepath.Join(root, "Bob")
			file := filepath.Join(folder, "wgse", "output.vcf")
			if err := os.MkdirAll(filepath.Dir(file), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(file, []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			catalog := "[entry]\nname = \"Bob\"\nkind = \"genome\"\n\n[[files]]\npath = \"wgse/output.vcf\"\nrole = \"vcf\"\norigin = \"generated\"\n"
			if err := os.WriteFile(filepath.Join(folder, library.GenomeConfigFileName), []byte(catalog), 0o600); err != nil {
				t.Fatal(err)
			}
			headers := map[string]string{auth.APITokenHeader: testDesktopToken}
			pid := library.PathID(folder)
			person := "/v1/library/people/" + pid
			resp, raw := doJSONString(t, client, http.MethodGet, desktop+person+"/removable-outputs", nil, headers)
			var preview library.LibraryRemovableOutputs
			if err := json.Unmarshal([]byte(raw), &preview); err != nil || resp.StatusCode != http.StatusOK || len(preview.Files) != 1 {
				t.Fatalf("preview: %d %s", resp.StatusCode, raw)
			}
			path := "/v1/library/outputs/delete"
			ids := []string{library.PathID(file)}
			body := map[string]any{"version": preview.Version, "confirmed": true}
			if route == "remove" {
				path = person + "/remove"
				body["delete_outputs"], body["delete_file_ids"] = true, ids
			} else {
				if route == "next" {
					path = "/api/next/library/outputs/delete"
				}
				body["person_id"], body["file_ids"] = pid, ids
			}
			resp, raw = doJSONString(t, client, http.MethodPost, remote+path, body, map[string]string{"Cookie": cookie})
			if resp.StatusCode != http.StatusForbidden || strings.Contains(raw, "deleted") || strings.Contains(raw, "output.vcf") {
				t.Fatalf("remote received a deletion receipt: %d %s", resp.StatusCode, raw)
			}
			resp, raw = doJSONString(t, client, http.MethodPost, desktop+path, body, headers)
			if route != "remove" {
				var receipt library.DeleteOutputsResult
				if err := json.Unmarshal([]byte(raw), &receipt); err != nil || resp.StatusCode != http.StatusOK || !receipt.RefreshRequired || !slices.Equal(receipt.Deleted, []string{file}) {
					t.Fatalf("missing committed deletion receipt: %d %s", resp.StatusCode, raw)
				}
				return
			}
			var detail struct {
				Code    string
				Deleted []string
			}
			var nested struct{ Error json.RawMessage }
			if err := json.Unmarshal([]byte(raw), &nested); err != nil {
				t.Fatal(err)
			}
			raw = string(nested.Error)
			if err := json.Unmarshal([]byte(raw), &detail); err != nil || resp.StatusCode != http.StatusConflict || detail.Code != "online_only" || !slices.Equal(detail.Deleted, []string{file}) {
				t.Fatalf("missing completed deletion on error: %d %s", resp.StatusCode, raw)
			}
		})
	}
}

func TestWriteNativeLibraryProblemPreservesDeletedPaths(t *testing.T) {
	deleted := []string{filepath.Join(t.TempDir(), "completed.vcf")}
	problem := &library.APIError{Status: http.StatusConflict, Code: "online_only", Message: "The remaining output is online-only."}
	for _, tc := range []struct {
		name                string
		path                string
		jobServerErrorShape bool
	}{
		{"nested", "/v1/library/outputs/delete", true},
		{"flat", "/api/next/library/outputs/delete", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			recorder := httptest.NewRecorder()
			request := httptest.NewRequest(http.MethodPost, tc.path, nil)
			server := &Server{}
			server.writeNativeLibraryProblem(recorder, request, problem, tc.jobServerErrorShape, deleted)
			if recorder.Code != problem.Status || recorder.Header().Get("Cache-Control") != "no-store, max-age=0" {
				t.Fatalf("status=%d headers=%v", recorder.Code, recorder.Header())
			}
			var body map[string]json.RawMessage
			if err := json.Unmarshal(recorder.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			messageKey := "error"
			if tc.jobServerErrorShape {
				if len(body) != 1 {
					t.Fatalf("expected nested error envelope: %s", recorder.Body.String())
				}
				var detail map[string]json.RawMessage
				if err := json.Unmarshal(body["error"], &detail); err != nil {
					t.Fatal(err)
				}
				body = detail
				messageKey = "message"
			}
			var code, message string
			var gotDeleted []string
			if err := json.Unmarshal(body["code"], &code); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(body[messageKey], &message); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal(body["deleted"], &gotDeleted); err != nil {
				t.Fatal(err)
			}
			if code != problem.Code || message != problem.Message || !slices.Equal(gotDeleted, deleted) {
				t.Fatalf("partial deletion error lost details: %s", recorder.Body.String())
			}
		})
	}
}

func deleteRemovalSettingsOutput(t *testing.T, s *Server, file, pid, version string) {
	t.Helper()
	body := map[string]any{"version": version, "confirmed": true, "person_id": pid, "file_ids": []string{library.PathID(file)}}
	req := desktopJSONRequest(t.Context(), http.MethodPost, "/v1/library/outputs/delete", []byte(mustJSON(t, body)), nil)
	rec := httptest.NewRecorder()
	s.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("removal: %d %s", rec.Code, rec.Body)
	}
	if _, err := os.Stat(file); !os.IsNotExist(err) {
		t.Fatalf("expected output to be deleted: %v", err)
	}
}

func TestRemovalSettingsSerializesPublication(t *testing.T) {
	var s *Server
	checked := false
	s, file, pid, version := removalMoveFixture(t, func() {
		// The output is gone, but the handler is still saving the catalog.
		checked = true
		if s.jobRestartMu.TryLock() {
			s.jobRestartMu.Unlock()
			t.Fatal("permission publication not serialized")
		}
		if _, err := os.Stat(filepath.Join(filepath.Dir(s.configFilePath), ".config.toml.lock")); !os.IsNotExist(err) {
			t.Fatalf("unexpected config lock: %v", err)
		}
	})
	deleteRemovalSettingsOutput(t, s, file, pid, version)
	if !checked {
		t.Fatal("removal did not reach catalog cleanup")
	}
	if err := auth.WithSettingsFileLock(s.configFilePath, func(string) error { return nil }); err != nil {
		t.Fatal(err)
	}
}

func TestRemovalSettingsReadOnlyDirectory(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX directory permissions")
	}
	s, file, pid, version := removalMoveFixture(t, nil)
	dir := filepath.Dir(s.configFilePath)
	if err := os.Chmod(dir, 0555); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	deleteRemovalSettingsOutput(t, s, file, pid, version)
}
