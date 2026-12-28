package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

func TestNextSettingsReportsDetectedNetworkCost(t *testing.T) {
	t.Parallel()
	for _, wantCost := range []string{"unconstrained", "constrained", "unknown"} {
		t.Run(wantCost, func(t *testing.T) {
			t.Parallel()
			tmp := t.TempDir()
			bundleDir := filepath.Join(tmp, "bundle")
			if err := os.MkdirAll(bundleDir, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(`{"id":"wgs-extract","version":"0.16.1","pages":[]}`), 0o600); err != nil {
				t.Fatal(err)
			}
			cfgPath := filepath.Join(tmp, "config.toml")
			if err := os.WriteFile(cfgPath, []byte("keep_awake = false\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			srv, err := New(Config{
				APIToken:            testDesktopToken,
				BundleRoot:          bundleDir,
				WorkspaceDir:        tmp,
				ConfigFilePath:      cfgPath,
				AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
				DetectNetworkCost:   func() string { return wantCost },
			})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()

			ts := httptest.NewServer(srv.Handler())
			defer ts.Close()
			hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

			r, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
			if r.StatusCode != http.StatusOK {
				t.Fatalf("POST /api/next/settings status = %d body=%v", r.StatusCode, body)
			}
			netObj, _ := body["network"].(map[string]any)
			if netObj["detectedCost"] != wantCost {
				t.Fatalf("network.detectedCost = %v, want %q", netObj["detectedCost"], wantCost)
			}

			// Verify automatic effective network mode respects detectedCost.
			wantEffective := "low"
			if wantCost == "unconstrained" {
				wantEffective = "full"
			}
			gotEffective := srv.effectiveNetworkModeFromSettings(map[string]any{
				"networkConsent": "accepted",
				"networkMode":    "automatic",
			}, wantCost)
			if gotEffective != wantEffective {
				t.Fatalf("effectiveNetworkModeFromSettings(automatic, %q) = %q, want %q", wantCost, gotEffective, wantEffective)
			}
		})
	}
}

func TestProblemReportOpenReturnURLAndFailureCode(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX mock script")
	}
	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "bundle")
	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(`{"id":"wgs-extract","version":"0.16.1","pages":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}

	diag := strings.Join([]string{
		"### Environment",
		"",
		"- wgsextract: 0.16.1 (source checkout, git 75aa5c97b)",
		"- Folders:",
		"  - Folder 1 (current folder): <path>/<name> — 120.5 GiB free",
		"  - Folder 2 (mygenomes_library): <path>/<name> — 4096.0 GiB free",
	}, "\n")
	q := url.Values{}
	q.Set("template", "bug_report.yml")
	q.Set("title", "Crash on CRAM")
	q.Set("diagnostics", diag)
	draftURL := problemReportIssuePage + "?" + q.Encode()
	payload, err := json.Marshal(map[string]any{
		"details": map[string]any{
			"url":              draftURL,
			"title":            "Crash on CRAM",
			"diagnostics":      diag,
			"description":      "",
			"privacy_warnings": []string{"WARNING: Sample names from <path>/<file>.csv could not be redacted. Check this report before sharing."},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	mockScript := "#!/bin/sh\ncat <<'EOF'\n" + string(payload) + "\nEOF\n"
	if err := os.WriteFile(filepath.Join(scriptsDir, "run-wgsextract.sh"), []byte(mockScript), 0o755); err != nil {
		t.Fatal(err)
	}

	fastCrypto := fastTestPasswordCrypto()
	pwHash, err := fastCrypto.HashPassword("remote-test-pw")
	if err != nil {
		t.Fatal(err)
	}

	var openerCalls int
	var openerErr error
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundleDir,
		WorkspaceDir:        tmp,
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
		RemotePasswordHash:  pwHash,
		PasswordCrypto:      &fastCrypto,
		DetectNetworkCost:   func() string { return "unconstrained" },
		OpenerLauncher: func(_ context.Context, _ opener.Command, _ opener.Options) error {
			openerCalls++
			return openerErr
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// Accept network consent in full mode.
	r, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings",
		map[string]any{"consent": "accepted", "mode": "full"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("save network-settings = %d", r.StatusCode)
	}

	// 1. Preview preserves git SHA and numbered redacted folders with distinct free space.
	r, preview := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/preview",
		map[string]any{"title": "Crash on CRAM"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("preview status = %d body=%v", r.StatusCode, preview)
	}
	privacyWarnings, ok := preview["privacy_warnings"].([]any)
	if !ok || len(privacyWarnings) != 1 || !strings.Contains(privacyWarnings[0].(string), "could not be redacted") {
		t.Fatalf("preview lost privacy warning: %v", preview)
	}
	gotDiag, _ := preview["diagnostics"].(string)
	if !strings.Contains(gotDiag, "git 75aa5c97b") || !strings.Contains(gotDiag, "Folder 1 (current folder)") || !strings.Contains(gotDiag, "Folder 2 (mygenomes_library)") {
		t.Fatalf("preview diagnostics missing git SHA or numbered folders:\n%s", gotDiag)
	}

	// 2. returnUrl=true returns the validated draft URL without launching host opener.
	draftID, _ := preview["id"].(string)
	r, openResp := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": draftID, "confirmed": true, "returnUrl": true}, hdr)
	if r.StatusCode != http.StatusOK || openResp["ok"] != true {
		t.Fatalf("open returnUrl=true status = %d body=%v", r.StatusCode, openResp)
	}
	returnedURL, _ := openResp["url"].(string)
	if !strings.HasPrefix(returnedURL, problemReportIssuePage+"?") {
		t.Fatalf("unexpected returned URL: %q", returnedURL)
	}
	if openerCalls != 0 {
		t.Fatalf("expected host opener not to be called for returnUrl=true, got %d calls", openerCalls)
	}
	// Replay must fail with 409 expired.
	r, replayResp := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": draftID, "confirmed": true, "returnUrl": true}, hdr)
	if r.StatusCode != http.StatusConflict || replayResp["code"] != "expired" {
		t.Fatalf("replayed returnUrl=true: status=%d body=%v", r.StatusCode, replayResp)
	}

	// 3. Network mode off still blocks returnUrl=true with 403.
	r, preview2 := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/preview",
		map[string]any{"title": "Crash on CRAM"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("preview2 status = %d", r.StatusCode)
	}
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings", map[string]any{"mode": "off"}, hdr)
	r, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": preview2["id"], "confirmed": true, "returnUrl": true}, hdr)
	if r.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 when network mode=off, got %d", r.StatusCode)
	}

	// 4. Unauthenticated requests get 401, and authenticated remote sign-in sessions remain
	//    strictly rejected with 403 desktop_only even with returnUrl=true.
	r, unauthResp := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": preview2["id"], "confirmed": true, "returnUrl": true}, nil)
	if r.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without desktop token, got status=%d body=%v", r.StatusCode, unauthResp)
	}
	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(req))
	}))
	defer remoteTS.Close()
	loginResp, _ := doJSON(t, remoteTS.Client(), http.MethodPost, remoteTS.URL+"/api/remote-access/login",
		map[string]any{"password": "remote-test-pw"}, nil)
	if loginResp.StatusCode != http.StatusOK || len(loginResp.Cookies()) == 0 {
		t.Fatalf("remote login failed: status=%d", loginResp.StatusCode)
	}
	remoteHdr := map[string]string{"Cookie": loginResp.Cookies()[0].Name + "=" + loginResp.Cookies()[0].Value}
	r, remoteResp := doJSON(t, remoteTS.Client(), http.MethodPost, remoteTS.URL+"/api/next/problem-report/open",
		map[string]any{"id": preview2["id"], "confirmed": true, "returnUrl": true}, remoteHdr)
	if r.StatusCode != http.StatusForbidden || remoteResp["code"] != "remote_forbidden" {
		t.Fatalf("expected 403 remote_forbidden on remote session with returnUrl=true, got status=%d body=%v", r.StatusCode, remoteResp)
	}

	// 5. Host opener failure returns 500 with code=open_failed.
	doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/network-settings", map[string]any{"mode": "full"}, hdr)
	openerErr = errors.New("xdg-open: no display")
	r, failResp := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/problem-report/open",
		map[string]any{"id": preview2["id"], "confirmed": true}, hdr)
	if r.StatusCode != http.StatusInternalServerError || failResp["code"] != "open_failed" {
		t.Fatalf("expected 500 code=open_failed on host opener error, got status=%d body=%v", r.StatusCode, failResp)
	}
	if openerCalls != 1 {
		t.Fatalf("expected 1 host opener call, got %d", openerCalls)
	}
}
