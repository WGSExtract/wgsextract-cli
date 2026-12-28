package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestDataCatalogRefreshChecksPreferenceAfterRuntimeProbe(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell stub")
	}
	dir := t.TempDir()
	py := filepath.Join(dir, "python3")
	if err := os.WriteFile(py, []byte("#!/bin/sh\necho '{\"status\":\"updated\"}'\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{AppSupportDir: dir, PythonExecutable: py, APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if err := srv.updateAppSettingsMap(func(m map[string]any) {
		m["networkConsent"], m["networkMode"] = "accepted", "full"
	}); err != nil {
		t.Fatal(err)
	}
	srv.cfg.IsOnlineOnlyPath = func(context.Context, string) (bool, error) {
		return false, srv.updateAppSettingsMap(func(m map[string]any) { m["checkForUpdatesAtLaunch"] = false })
	}
	rec := httptest.NewRecorder()
	srv.handleDataCatalogRefresh(rec, httptest.NewRequest(http.MethodPost, "/", nil), requestAuthInfo{})
	var reply dataCatalogRefreshResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &reply); err != nil || reply.Status != "disabled" {
		t.Fatalf("wanted disabled after runtime probe, got %s", rec.Body)
	}
}

func TestDataCatalogRefreshRespectsStartupUpdatePolicyAndInvalidatesCache(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell stub python script test is POSIX-only")
	}
	tmp := t.TempDir()
	invokedFile := filepath.Join(tmp, "invoked.txt")
	fakePy := filepath.Join(tmp, "python3")
	script := "#!/bin/sh\n" +
		"if [ \"$1\" = \"-c\" ]; then exit 0; fi\n" +
		"printf '%s\\n' \"$*\" > \"" + invokedFile + "\"\n" +
		"printf '{\"status\":\"updated\",\"catalogVersion\":\"v0.19.0\"}\\n'\n"
	if err := os.WriteFile(fakePy, []byte(script), 0o755); err != nil {
		t.Fatalf("write fake python: %v", err)
	}

	srv, err := New(Config{
		AppSupportDir:    tmp,
		PythonExecutable: fakePy,
		APIToken:         testDesktopToken,
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	hdr := map[string]string{
		"Origin":            ts.URL,
		auth.APITokenHeader: testDesktopToken,
	}

	// 1. Fresh install (consent pending, effective mode off): refuses without invoking Python.
	resp, raw := postTypedJSON(t, ts.Client(), ts.URL+"/api/data-catalog/refresh", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("pending refresh status = %d, want 200 (%s)", resp.StatusCode, string(raw))
	}
	var out dataCatalogRefreshResponse
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("decode pending response: %v", err)
	}
	if out.Status != "offline" && out.Status != "disabled" {
		t.Fatalf("pending refresh status = %q, want offline/disabled", out.Status)
	}
	if _, err := os.Stat(invokedFile); !os.IsNotExist(err) {
		t.Fatalf("expected python not to be invoked when consent is pending")
	}

	// 2. Consent accepted, then allowUpdateChecks=false + network mode full: still refuses.
	postTypedJSON(t, ts.Client(), ts.URL+"/api/network-settings", map[string]any{
		"consent": "accepted",
	}, hdr)
	postTypedJSON(t, ts.Client(), ts.URL+"/api/network-settings", map[string]any{
		"mode":              "full",
		"allowUpdateChecks": false,
	}, hdr)
	resp, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/data-catalog/refresh", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("disabled refresh status = %d, want 200", resp.StatusCode)
	}
	_ = json.Unmarshal(raw, &out)
	if out.Status != "disabled" {
		t.Fatalf("disabled refresh status = %q, want disabled", out.Status)
	}
	if _, err := os.Stat(invokedFile); !os.IsNotExist(err) {
		t.Fatalf("expected python not to be invoked when allowUpdateChecks=false")
	}

	// 3. Consent accepted + allowUpdateChecks=true + mode=low: invokes refresh and bumps ref cache epoch.
	postTypedJSON(t, ts.Client(), ts.URL+"/api/network-settings", map[string]any{
		"allowUpdateChecks": true,
		"mode":              "low",
	}, hdr)
	srv.refProbeCache.mu.Lock()
	epochBefore := srv.refProbeCache.epoch
	srv.refProbeCache.mu.Unlock()
	resp, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/data-catalog/refresh", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("enabled refresh status = %d, want 200 (%s)", resp.StatusCode, string(raw))
	}
	out = dataCatalogRefreshResponse{}
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("decode enabled response: %v", err)
	}
	if out.Status != "updated" || out.CatalogVersion != "v0.19.0" {
		t.Fatalf("enabled refresh = %+v, want updated v0.19.0", out)
	}
	srv.refProbeCache.mu.Lock()
	epochAfter := srv.refProbeCache.epoch
	srv.refProbeCache.mu.Unlock()
	if epochAfter <= epochBefore {
		t.Fatalf("expected references cache epoch to advance after catalog update")
	}
	argsBytes, err := os.ReadFile(invokedFile)
	if err != nil {
		t.Fatalf("expected python to be invoked: %v", err)
	}
	argsStr := string(argsBytes)
	if !strings.Contains(argsStr, "--allow-update-checks") || !strings.Contains(argsStr, "--network low") {
		t.Fatalf("unexpected python args: %q", argsStr)
	}
}
