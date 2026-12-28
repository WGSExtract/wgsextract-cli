package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/viewer"
)

// P1 #1: Credential import enforces the selected picker's authority:
//   - Native picker mode refuses caller-supplied selection paths (never falls through to manual typed paths).
//   - Browse mode re-lists through the guarded browse endpoint, rejects unlisted files, and opens relative to
//     the verified root without following replacement symlinks.
//   - Manual mode accepts typed paths only when neither native picker nor job server is configured.
func TestViewerRemoteImport_EnforcesPickerModeAuthorityAndBrowseNoFollow(t *testing.T) {
	t.Parallel()
	remoteToken := "remote-server-bearer-token-0123456789abcdef"

	// 1. Native picker mode: supplying `selection` MUST return 400 without importing or revoking existing connection.
	t.Run("native_rejects_supplied_selection", func(t *testing.T) {
		var pickedTOML string
		var typedTOML string
		pickerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			_ = json.NewEncoder(w).Encode(viewerNativePickerResult{Path: pickedTOML})
		}))
		defer pickerSrv.Close()
		pu, _ := url.Parse(pickerSrv.URL)
		pickerPort, _ := strconv.Atoi(pu.Port())

		fx := newViewerTestFixture(t, func(cfg *Config, f *viewerTestFixture) {
			pickedTOML = filepath.Join(f.root, "picked.toml")
			typedTOML = filepath.Join(f.root, "typed.toml")
			if err := os.WriteFile(pickedTOML, []byte(fmt.Sprintf("url = \"http://127.0.0.1:41111/v1\"\ntoken = %q\n", remoteToken)), 0o600); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(typedTOML, []byte(fmt.Sprintf("url = \"http://127.0.0.1:42222/v1\"\ntoken = %q\n", remoteToken)), 0o600); err != nil {
				t.Fatal(err)
			}
			cfg.NativePickerPort = pickerPort
		})

		// First import legitimately via native picker.
		r1 := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
			Title:     "Import",
			RequestID: "native-ok-1",
		}, fx.apiToken)
		var origStatus viewer.RemoteStatus
		_ = json.NewDecoder(r1.Body).Decode(&origStatus)
		_ = r1.Body.Close()
		if r1.StatusCode != http.StatusOK || origStatus.Destination != "http://127.0.0.1:41111/v1" {
			t.Fatalf("initial native import failed: status=%d doc=%+v", r1.StatusCode, origStatus)
		}

		// Now attempt to bypass native picker by sending a typed `selection`.
		rawSel, _ := json.Marshal(typedTOML)
		r2 := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
			Title:     "Import",
			RequestID: "native-bypass-1",
			Selection: rawSel,
		}, fx.apiToken)
		_ = r2.Body.Close()
		if r2.StatusCode != http.StatusBadRequest {
			t.Fatalf("native mode with supplied selection: got status=%d want 400", r2.StatusCode)
		}

		// Original connection must remain active and unchanged!
		r3 := fx.postJSON(t, "/api/viewer/remote/status", struct{}{}, fx.apiToken)
		var afterStatus viewer.RemoteStatus
		_ = json.NewDecoder(r3.Body).Decode(&afterStatus)
		_ = r3.Body.Close()
		if afterStatus.ID != origStatus.ID || afterStatus.Destination != origStatus.Destination {
			t.Fatalf("status changed after rejected native bypass: got %+v want %+v", afterStatus, origStatus)
		}
	})

	// 2. Browse mode: rejects typed string, rejects unlisted TOML, rejects symlinked parent even if listed, accepts listed regular TOML.
	t.Run("browse_relists_and_refuses_symlinks", func(t *testing.T) {
		rootDir := t.TempDir()
		if canon, err := filepath.EvalSymlinks(rootDir); err == nil {
			rootDir = canon
		}
		outsideDir := t.TempDir()
		if canon, err := filepath.EvalSymlinks(outsideDir); err == nil {
			outsideDir = canon
		}
		subDir := filepath.Join(rootDir, "configs")
		if err := os.MkdirAll(subDir, 0o755); err != nil {
			t.Fatal(err)
		}
		listedTOML := filepath.Join(subDir, "listed.toml")
		unlistedTOML := filepath.Join(subDir, "unlisted.toml")
		outsideTOML := filepath.Join(outsideDir, "outside.toml")
		tomlBody := fmt.Sprintf("url = \"http://127.0.0.1:43333/v1\"\ntoken = %q\n", remoteToken)
		for _, p := range []string{listedTOML, unlistedTOML, outsideTOML} {
			if err := os.WriteFile(p, []byte(tomlBody), 0o600); err != nil {
				t.Fatal(err)
			}
		}

		symlinkEscapePath := ""
		if runtime.GOOS != "windows" {
			escapeLink := filepath.Join(rootDir, "escape")
			if err := os.Symlink(outsideDir, escapeLink); err != nil {
				t.Fatal(err)
			}
			symlinkEscapePath = "escape/outside.toml"
		}

		sum := sha256.Sum256([]byte(rootDir))
		rootID := hex.EncodeToString(sum[:])

		upstreamToken := "upstream-browse-token-0123456789abcdef"
		upstreamSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer "+upstreamToken {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			switch r.URL.Path {
			case "/v1":
				_ = json.NewEncoder(w).Encode(map[string]any{"allowed_paths": []string{rootDir}})
			case "/v1/browse":
				rel := r.URL.Query().Get("path")
				entries := []browseEntry{}
				switch rel {
				case "configs":
					// Intentionally omit unlisted.toml!
					entries = append(entries, browseEntry{Root: rootID, Path: "configs/listed.toml", Name: "listed.toml", Kind: "file"})
				case "escape":
					// Even if a compromised/stale browse listing reports escape/outside.toml,
					// ImportFromRoot MUST refuse following the symlinked parent directory!
					if symlinkEscapePath != "" {
						entries = append(entries, browseEntry{Root: rootID, Path: symlinkEscapePath, Name: "outside.toml", Kind: "file"})
					}
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"entries": entries, "truncated": false})
			default:
				w.WriteHeader(http.StatusNotFound)
			}
		}))
		defer upstreamSrv.Close()

		fx := newViewerTestFixture(t, func(cfg *Config, _ *viewerTestFixture) {
			cfg.NativePickerPort = 0
			u, err := url.Parse(upstreamSrv.URL)
			if err != nil {
				t.Fatal(err)
			}
			cfg.UpstreamURL = u
			cfg.UpstreamToken = upstreamToken
		})

		// Empty selection returns {"picker":"browse"}.
		{
			r := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{Title: "Import"}, fx.apiToken)
			var resp viewerPickerResponse
			_ = json.NewDecoder(r.Body).Decode(&resp)
			_ = r.Body.Close()
			if r.StatusCode != http.StatusOK || resp.Picker != "browse" {
				t.Fatalf("expected browse picker mode, got status=%d resp=%+v", r.StatusCode, resp)
			}
		}

		// Typed string selection in browse mode is rejected (400).
		{
			rawSel, _ := json.Marshal(listedTOML)
			r := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
				Title:     "Import",
				RequestID: "browse-typed-1",
				Selection: rawSel,
			}, fx.apiToken)
			_ = r.Body.Close()
			if r.StatusCode != http.StatusBadRequest {
				t.Fatalf("typed selection in browse mode: got status=%d want 400", r.StatusCode)
			}
		}

		// Unlisted TOML inside the root is rejected (403).
		{
			rawSel, _ := json.Marshal(viewerBrowseSelection{Root: rootID, Path: "configs/unlisted.toml"})
			r := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
				Title:     "Import",
				RequestID: "browse-unlisted-1",
				Selection: rawSel,
			}, fx.apiToken)
			_ = r.Body.Close()
			if r.StatusCode != http.StatusForbidden {
				t.Fatalf("unlisted TOML in browse mode: got status=%d want 403", r.StatusCode)
			}
		}

		// Symlinked parent directory inside the root is rejected (403) even when listed!
		if symlinkEscapePath != "" {
			rawSel, _ := json.Marshal(viewerBrowseSelection{Root: rootID, Path: symlinkEscapePath})
			r := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
				Title:     "Import",
				RequestID: "browse-symlink-1",
				Selection: rawSel,
			}, fx.apiToken)
			_ = r.Body.Close()
			if r.StatusCode != http.StatusForbidden {
				t.Fatalf("symlinked parent in browse mode: got status=%d want 403", r.StatusCode)
			}
		}

		// Listed regular TOML inside verified root succeeds (200).
		{
			rawSel, _ := json.Marshal(viewerBrowseSelection{Root: rootID, Path: "configs/listed.toml"})
			r := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
				Title:     "Import",
				RequestID: "browse-ok-1",
				Selection: rawSel,
			}, fx.apiToken)
			var st viewer.RemoteStatus
			_ = json.NewDecoder(r.Body).Decode(&st)
			_ = r.Body.Close()
			if r.StatusCode != http.StatusOK || st.Destination != "http://127.0.0.1:43333/v1" {
				t.Fatalf("listed regular TOML in browse mode: got status=%d st=%+v", r.StatusCode, st)
			}
		}
	})

	// 3. Manual mode (no native picker, no job server): accepts typed path.
	t.Run("manual_accepts_typed_path", func(t *testing.T) {
		var typedTOML string
		fx := newViewerTestFixture(t, func(cfg *Config, f *viewerTestFixture) {
			cfg.NativePickerPort = 0
			cfg.UpstreamURL = nil
			typedTOML = filepath.Join(f.root, "manual.toml")
			if err := os.WriteFile(typedTOML, []byte(fmt.Sprintf("url = \"http://127.0.0.1:44444/v1\"\ntoken = %q\n", remoteToken)), 0o600); err != nil {
				t.Fatal(err)
			}
		})

		r0 := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{Title: "Import"}, fx.apiToken)
		var resp viewerPickerResponse
		_ = json.NewDecoder(r0.Body).Decode(&resp)
		_ = r0.Body.Close()
		if r0.StatusCode != http.StatusOK || resp.Picker != "manual" {
			t.Fatalf("expected manual picker mode, got status=%d resp=%+v", r0.StatusCode, resp)
		}

		rawSel, _ := json.Marshal(typedTOML)
		r1 := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
			Title:     "Import",
			RequestID: "manual-ok-1",
			Selection: rawSel,
		}, fx.apiToken)
		var st viewer.RemoteStatus
		_ = json.NewDecoder(r1.Body).Decode(&st)
		_ = r1.Body.Close()
		if r1.StatusCode != http.StatusOK || st.Destination != "http://127.0.0.1:44444/v1" {
			t.Fatalf("manual typed import failed: status=%d st=%+v", r1.StatusCode, st)
		}
	})
}

// P1 #2 (HTTP route): /api/viewer/remote/forget returns 500 when config deletion fails with a non-ENOENT
// error while still immediately revoking active remote viewer grants and clearing in-memory status.
func TestViewerRemoteForget_RoutePropagatesDeletionFailure(t *testing.T) {
	t.Parallel()
	remoteToken := "remote-server-bearer-token-0123456789abcdef"
	remoteSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+remoteToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("ETag", `"v1"`)
		w.Header().Set("Content-Range", "bytes 0-0/4")
		w.Header().Set("Content-Length", "1")
		w.WriteHeader(http.StatusPartialContent)
		if r.Method != http.MethodHead {
			_, _ = w.Write([]byte("A"))
		}
	}))
	defer remoteSrv.Close()

	var remoteCfgFile string
	var manualTOML string
	fx := newViewerTestFixture(t, func(cfg *Config, f *viewerTestFixture) {
		cfg.NativePickerPort = 0
		remoteCfgFile = filepath.Join(f.root, "remote-viewer-store", "config.toml")
		cfg.RemoteViewerConfigFile = remoteCfgFile
		manualTOML = filepath.Join(f.root, "import.toml")
		if err := os.WriteFile(manualTOML, []byte(fmt.Sprintf("url = %q\ntoken = %q\n", remoteSrv.URL+"/v1", remoteToken)), 0o600); err != nil {
			t.Fatal(err)
		}
	})

	// Import connection and enable network consent.
	rawSel, _ := json.Marshal(manualTOML)
	rImp := fx.postJSON(t, "/api/viewer/remote/import", viewerRemoteImportRequest{
		Title:     "Import",
		RequestID: "forget-imp-1",
		Selection: rawSel,
	}, fx.apiToken)
	var st viewer.RemoteStatus
	_ = json.NewDecoder(rImp.Body).Decode(&st)
	_ = rImp.Body.Close()
	if rImp.StatusCode != http.StatusOK || st.ID == "" {
		t.Fatalf("import failed: status=%d st=%+v", rImp.StatusCode, st)
	}

	rNet := fx.postJSON(t, "/api/network-settings", struct {
		Consent string `json:"consent"`
	}{Consent: "deferred"}, fx.apiToken)
	_ = rNet.Body.Close()

	rOpen := fx.postJSON(t, "/api/viewer/remote/open", viewerRemoteOpenRequest{
		RequestID: "forget-open-1",
		ID:        st.ID,
		Path:      "/srv/sample.bam",
		Index:     "/srv/sample.bam.bai",
		Reference: "/srv/ref.fa",
		Locus:     "chr1:1-4",
		Confirmed: true,
	}, fx.apiToken)
	var sess viewer.Session
	_ = json.NewDecoder(rOpen.Body).Decode(&sess)
	_ = rOpen.Body.Close()
	if rOpen.StatusCode != http.StatusOK || sess.ID == "" {
		t.Fatalf("remote open failed: status=%d", rOpen.StatusCode)
	}

	// Replace persisted config file with a non-empty directory so os.Remove fails with non-ENOENT.
	if err := os.Remove(remoteCfgFile); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(remoteCfgFile, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(remoteCfgFile, "blocker"), []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}

	rForget := fx.postJSON(t, "/api/viewer/remote/forget", struct{}{}, fx.apiToken)
	_ = rForget.Body.Close()
	if rForget.StatusCode != http.StatusInternalServerError {
		t.Fatalf("forget with unremovable config file: got status=%d want 500", rForget.StatusCode)
	}

	// Active remote grant MUST already be revoked (401) despite deletion error.
	trk := sess.Files.Tracks[0]
	req, _ := http.NewRequest(http.MethodGet, fx.baseURL+trk.URL, nil)
	req.Header.Set(viewer.TokenHeader, trk.Headers[strings.ToLower(viewer.TokenHeader)])
	rData, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = rData.Body.Close()
	if rData.StatusCode != http.StatusUnauthorized {
		t.Fatalf("grant after failed forget: got status=%d want 401", rData.StatusCode)
	}

	// Status MUST be empty in memory.
	rSt := fx.postJSON(t, "/api/viewer/remote/status", struct{}{}, fx.apiToken)
	var afterSt viewer.RemoteStatus
	if rSt.StatusCode != http.StatusOK {
		rSt.Body.Close()
		t.Fatalf("status after forget: %d", rSt.StatusCode)
	}
	if err := json.NewDecoder(rSt.Body).Decode(&afterSt); err != nil {
		rSt.Body.Close()
		t.Fatalf("decode status after forget: %v", err)
	}
	_ = rSt.Body.Close()
	if afterSt.ID != "" || afterSt.Destination != "" {
		t.Fatalf("status after failed forget: got %+v want empty", afterSt)
	}
}

// P1 #7: Viewer local data validates the viewer token BEFORE reading settings on disk,
// and resolveViewerLibraries fails closed on malformed or oversized settings TOML.
func TestViewerSettings_TokenPrecheckAndFailClosedOnInvalidOrOversized(t *testing.T) {
	t.Parallel()
	fx := newViewerTestFixture(t, nil)

	// Write syntactically invalid TOML to config.toml.
	if err := os.WriteFile(fx.configFile, []byte("mygenomes_library = [unclosed\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Unauthenticated / invalid-token request to /viewer-data/* MUST return 401 BEFORE reading config.toml!
	{
		req, _ := http.NewRequest(http.MethodGet, fx.baseURL+"/viewer-data/invalid-session/invalid-file", nil)
		req.Header.Set(viewer.TokenHeader, "wrong-token")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusUnauthorized {
			t.Fatalf("unauthenticated /viewer-data with broken settings: got status=%d want 401", resp.StatusCode)
		}
	}

	// 2. Authenticated /api/viewer/open with invalid TOML MUST fail closed (500), never silently use default roots!
	{
		r := fx.postJSON(t, "/api/viewer/open", viewerOpenRequest{
			Path:  fx.inputBAM,
			Locus: "chr1:1-4",
		}, fx.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusInternalServerError {
			t.Fatalf("invalid settings TOML on /api/viewer/open: got status=%d want 500", r.StatusCode)
		}
	}

	// 3. Oversized (> 1 MiB) config.toml MUST fail closed (500).
	{
		oversized := append([]byte("# "), bytes.Repeat([]byte("A"), int(maxViewerSettingsBytes)+1024)...)
		if err := os.WriteFile(fx.configFile, oversized, 0o600); err != nil {
			t.Fatal(err)
		}
		r := fx.postJSON(t, "/api/viewer/open", viewerOpenRequest{
			Path:  fx.inputBAM,
			Locus: "chr1:1-4",
		}, fx.apiToken)
		_ = r.Body.Close()
		if r.StatusCode != http.StatusInternalServerError {
			t.Fatalf("oversized settings TOML on /api/viewer/open: got status=%d want 500", r.StatusCode)
		}
	}
}
