package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

// TestP3S2DisablingDestructiveModeAfterStartupUpdatesNativeDeleteGate verifies P1-6:
// applying allow_removals=false via desktop settings restart publishes the disabled
// destructive policy to NativeLibrary so BOTH delete routes and remove-person refuse with 403 destructive.
func TestP3S2DisablingDestructiveModeAfterStartupUpdatesNativeDeleteGate(t *testing.T) {
	base := realServerTempDir(t)
	libRoot := filepath.Join(base, "genomes")
	wsDir := filepath.Join(base, "workspace")
	aliceDir := filepath.Join(libRoot, "Alice")
	wgseDir := filepath.Join(aliceDir, "wgse")
	if err := os.MkdirAll(wgseDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(wsDir, "server"), 0o700); err != nil {
		t.Fatal(err)
	}

	genVCF := filepath.Join(wgseDir, "alice_called.vcf.gz")
	if err := os.WriteFile(genVCF, buildServerTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "genome-config.toml"), []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	cfgPath := filepath.Join(wsDir, "config.toml")
	cfgContent := fmt.Sprintf("server_allowed_paths = [%q]\n\n[server]\nallow_removals = true\n", libRoot)
	if err := os.WriteFile(cfgPath, []byte(cfgContent), 0o600); err != nil {
		t.Fatal(err)
	}
	cfgTarget, err := auth.RealPathAllowingMissing(cfgPath)
	if err != nil {
		t.Fatal(err)
	}

	makeUpstream := func(tok string) *httptest.Server {
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer "+tok {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			if r.URL.Path == "/v1/jobs" {
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"jobs":[]}`))
				return
			}
			w.WriteHeader(http.StatusNotFound)
		}))
	}

	initialUpstream := makeUpstream("tok-init")
	defer initialUpstream.Close()
	initURL, _ := url.Parse(initialUpstream.URL)

	var spawned []*httptest.Server
	defer func() {
		for _, s := range spawned {
			s.Close()
		}
	}()
	var restartSeq atomic.Int32
	initialDestructive := true

	libSvc := library.NewService(library.Options{
		AllowedRoots:     []string{libRoot},
		MyGenomesRoot:    libRoot,
		RegistryPath:     filepath.Join(wsDir, "server", "library.json"),
		AllowDestructive: true,
	})

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     wsDir,
		ConfigFilePath:   cfgPath,
		UpstreamURL:      initURL,
		UpstreamToken:    "tok-init",
		AllowDestructive: true,
		NativeLibrary:    libSvc,
		JobServerLifecycle: &JobServerLifecycle{
			ActiveDestructiveAllowed: &initialDestructive,
			Stop:                     func(_ context.Context) error { return nil },
			Start: func(_ context.Context) (*url.URL, string, bool, error) {
				doc, rerr := readConfigTOMLDoc(cfgTarget)
				if rerr != nil {
					return nil, "", false, rerr
				}
				allowRem := extractEditableSettings(doc)["allow_removals"] == true
				tok := fmt.Sprintf("tok-restart-%d", restartSeq.Add(1))
				up := makeUpstream(tok)
				spawned = append(spawned, up)
				u, _ := url.Parse(up.URL)
				return u, tok, allowRem, nil
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(testServerPort(ts))
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	aliceID := library.PathID(aliceDir)
	vcfID := library.PathID(genVCF)

	// 1. Before disabling: preview reports destructive_allowed=true.
	resp, raw := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library/people/"+aliceID+"/removable-outputs", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET removable-outputs before disable: %d %s", resp.StatusCode, raw)
	}
	var preview library.LibraryRemovableOutputs
	if err := json.Unmarshal([]byte(raw), &preview); err != nil {
		t.Fatal(err)
	}
	if !preview.DestructiveAllowed || len(preview.Files) != 1 {
		t.Fatalf("expected destructive_allowed=true and 1 file before disable, got %+v", preview)
	}

	// 2. Save allow_removals=false via POST /api/next/settings/save.
	resp, raw = doJSONString(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   cfgPath,
		"target": cfgTarget,
		"values": map[string]any{"allow_removals": false},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save: %d %s", resp.StatusCode, raw)
	}

	// 3. Apply via POST /api/next/settings/allowed-roots (action: apply) -> restarts managed server with destructive=false.
	resp, raw = doJSONString(t, client, http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":   cfgPath,
		"target": cfgTarget,
		"action": "apply",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/allowed-roots apply: %d %s", resp.StatusCode, raw)
	}
	var permResp struct {
		RemovalsRestartRequired bool `json:"removalsRestartRequired"`
	}
	if err := json.Unmarshal([]byte(raw), &permResp); err != nil {
		t.Fatal(err)
	}
	if permResp.RemovalsRestartRequired {
		t.Fatalf("expected removalsRestartRequired=false after apply, got %s", raw)
	}
	if restartSeq.Load() != 1 {
		t.Fatalf("expected managed server restart on removals apply, got %d", restartSeq.Load())
	}

	// 4. Preview now reports destructive_allowed=false.
	resp, raw = doJSONString(t, client, http.MethodGet, ts.URL+"/v1/library/people/"+aliceID+"/removable-outputs", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET removable-outputs after disable: %d %s", resp.StatusCode, raw)
	}
	var previewAfter library.LibraryRemovableOutputs
	if err := json.Unmarshal([]byte(raw), &previewAfter); err != nil {
		t.Fatal(err)
	}
	if previewAfter.DestructiveAllowed {
		t.Fatalf("expected destructive_allowed=false after disable, got %+v", previewAfter)
	}

	// 5. BOTH delete routes AND remove-person(delete_outputs=true) MUST refuse with 403 destructive!
	deleteCases := []struct {
		name string
		path string
		body map[string]any
	}{
		{
			name: "/v1/library/outputs/delete",
			path: "/v1/library/outputs/delete",
			body: map[string]any{
				"version":   previewAfter.Version,
				"confirmed": true,
				"person_id": aliceID,
				"file_ids":  []string{vcfID},
			},
		},
		{
			name: "/api/next/library/outputs/delete",
			path: "/api/next/library/outputs/delete",
			body: map[string]any{
				"version":   previewAfter.Version,
				"confirmed": true,
				"person_id": aliceID,
				"file_ids":  []string{vcfID},
			},
		},
		{
			name: "/v1/library/people/{id}/remove with delete_outputs",
			path: "/v1/library/people/" + aliceID + "/remove",
			body: map[string]any{
				"version":         previewAfter.Version,
				"confirmed":       true,
				"delete_outputs":  true,
				"delete_file_ids": []string{vcfID},
			},
		},
	}
	for _, tc := range deleteCases {
		resp, raw = doJSONString(t, client, http.MethodPost, ts.URL+tc.path, tc.body, desktopHdr)
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("%s: expected 403 destructive, got %d %s", tc.name, resp.StatusCode, raw)
		}
		if _, err := os.Stat(genVCF); err != nil {
			t.Fatalf("%s deleted generated file despite destructive disabled: %v", tc.name, err)
		}
	}
}
