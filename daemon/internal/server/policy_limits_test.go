package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func TestServerConstantsMatchCentralPolicy(t *testing.T) {
	resolved := policy.Default()
	limits := resolved.Limits

	if defaultMaxJSONBodyBytes != limits.HTTP.MaxBodyBytes {
		t.Fatalf("defaultMaxJSONBodyBytes = %d, want %d", defaultMaxJSONBodyBytes, limits.HTTP.MaxBodyBytes)
	}
	if defaultLoginBodyReadTimeout != time.Duration(limits.HTTP.LoginBodyReadTimeoutSeconds)*time.Second {
		t.Fatalf("defaultLoginBodyReadTimeout = %v, want %ds", defaultLoginBodyReadTimeout, limits.HTTP.LoginBodyReadTimeoutSeconds)
	}
	if defaultUpstreamResponseHeaderTimeout != time.Duration(limits.HTTP.UpstreamResponseHeaderTimeoutSeconds)*time.Second {
		t.Fatalf("defaultUpstreamResponseHeaderTimeout = %v, want %ds", defaultUpstreamResponseHeaderTimeout, limits.HTTP.UpstreamResponseHeaderTimeoutSeconds)
	}

	if artifactSandboxCSP != limits.CSP.ArtifactSandbox {
		t.Fatalf("artifactSandboxCSP drifted from central policy")
	}
	if maxInlineArtifactBytes != limits.Artifacts.MaxInlineBytes {
		t.Fatalf("maxInlineArtifactBytes = %d, want %d", maxInlineArtifactBytes, limits.Artifacts.MaxInlineBytes)
	}
	if maxArtifactFilenameChars != limits.Artifacts.MaxFilenameChars {
		t.Fatalf("maxArtifactFilenameChars = %d, want %d", maxArtifactFilenameChars, limits.Artifacts.MaxFilenameChars)
	}
	if len(inlineContentTypes) != len(limits.Artifacts.InlineContentTypes) {
		t.Fatalf("inlineContentTypes len = %d, want %d", len(inlineContentTypes), len(limits.Artifacts.InlineContentTypes))
	}
	for ext, wantType := range limits.Artifacts.InlineContentTypes {
		if got := inlineContentTypes[ext]; got != wantType {
			t.Fatalf("inlineContentTypes[%q] = %q, want %q", ext, got, wantType)
		}
	}
	for _, ext := range limits.Artifacts.SystemOpenableExtraExtensions {
		if !systemOpenableArtifact("sample" + ext) {
			t.Fatalf("systemOpenableArtifact rejected policy extension %q", ext)
		}
		if _, ok := systemOpenableExtraExts[strings.ToLower(ext)]; !ok {
			t.Fatalf("systemOpenableExtraExts missing %q", ext)
		}
	}

	if fileNavigationCookieName != limits.Auth.FileNavigationCookie {
		t.Fatalf("fileNavigationCookieName = %q, want %q", fileNavigationCookieName, limits.Auth.FileNavigationCookie)
	}
	if fileNavigationLifetime != limits.Auth.FileNavigationLifetimeSeconds {
		t.Fatalf("fileNavigationLifetime = %d, want %d", fileNavigationLifetime, limits.Auth.FileNavigationLifetimeSeconds)
	}

	if viewerMaxFallbackBytes != limits.Viewer.MaxFallbackBytes {
		t.Fatalf("viewerMaxFallbackBytes = %d, want %d", viewerMaxFallbackBytes, limits.Viewer.MaxFallbackBytes)
	}
	if viewerMaxClosedRangeBytes != limits.Viewer.MaxClosedRangeBytes {
		t.Fatalf("viewerMaxClosedRangeBytes = %d, want %d", viewerMaxClosedRangeBytes, limits.Viewer.MaxClosedRangeBytes)
	}

	if maxResultDocumentBytes != limits.Queries.MaxResultDocumentBytes {
		t.Fatalf("maxResultDocumentBytes = %d, want %d", maxResultDocumentBytes, limits.Queries.MaxResultDocumentBytes)
	}
	wantMode, err := strconv.ParseUint(limits.Auth.CredentialFileModeOctal, 8, 32)
	if err != nil {
		t.Fatalf("parse credential_file_mode_octal: %v", err)
	}
	if uint64(configCredentialMode) != wantMode {
		t.Fatalf("configCredentialMode = %#o, want %#o", configCredentialMode, wantMode)
	}

	if nextDefaultSettings["server_max_jobs"] != int64(limits.Jobs.ServerMaxJobs) ||
		nextDefaultSettings["server_job_history_min_jobs"] != int64(limits.Jobs.HistoryMinJobs) ||
		nextDefaultSettings["server_job_history_max_bytes"] != limits.Jobs.HistoryMaxBytes ||
		nextDefaultSettings["working_copy_max_size"] != int64(limits.Storage.WorkingCopyMaxSizeGiB) ||
		nextDefaultSettings["working_copy_idle_hours"] != int64(limits.Storage.WorkingCopyIdleHours) {
		t.Fatalf("nextDefaultSettings drifted from central policy")
	}

	if maxRelatednessTableBytes != limits.Queries.MaxRelatednessTableBytes {
		t.Fatalf("maxRelatednessTableBytes = %d, want %d", maxRelatednessTableBytes, limits.Queries.MaxRelatednessTableBytes)
	}
	wantLogQuery := fmt.Sprintf("tail=%d&max_bytes=%d", limits.Jobs.LogPreviewTailLines, limits.Jobs.LogPreviewMaxBytes)
	if nextLogPreviewQuery != wantLogQuery {
		t.Fatalf("nextLogPreviewQuery = %q, want %q", nextLogPreviewQuery, wantLogQuery)
	}

	if maxUpstreamJSONBytes != limits.Queries.MaxJSONBytes {
		t.Fatalf("maxUpstreamJSONBytes = %d, want %d", maxUpstreamJSONBytes, limits.Queries.MaxJSONBytes)
	}
	if maxBrowseQueryParamLength != limits.Library.MaxBrowsePathLength {
		t.Fatalf("maxBrowseQueryParamLength = %d, want %d", maxBrowseQueryParamLength, limits.Library.MaxBrowsePathLength)
	}
	if library.MaxDepth != limits.Library.MaxDepth ||
		library.MaxEntries != limits.Library.MaxEntries ||
		library.MaxFiles != limits.Library.MaxFiles {
		t.Fatalf("library scan bounds = (%d, %d, %d), want (%d, %d, %d)",
			library.MaxDepth, library.MaxEntries, library.MaxFiles,
			limits.Library.MaxDepth, limits.Library.MaxEntries, limits.Library.MaxFiles)
	}

	if rerunApprovalLifetime != time.Duration(limits.Jobs.RerunApprovalLifetimeSeconds)*time.Second ||
		maxRerunApprovals != limits.Jobs.MaxRerunApprovals ||
		maxRerunPlanBytes != limits.Jobs.MaxRerunPlanBytes {
		t.Fatalf("rerun limits drifted from central policy")
	}

	if photoMaxBodyBytes != limits.PersonPhoto.MaxBytes {
		t.Fatalf("photoMaxBodyBytes = %d, want %d", photoMaxBodyBytes, limits.PersonPhoto.MaxBytes)
	}
	if len(allowedProxyPhotoTypes) != len(limits.PersonPhoto.AllowedMediaTypes) {
		t.Fatalf("allowedProxyPhotoTypes len = %d, want %d", len(allowedProxyPhotoTypes), len(limits.PersonPhoto.AllowedMediaTypes))
	}
	for _, mediaType := range limits.PersonPhoto.AllowedMediaTypes {
		if _, ok := allowedProxyPhotoTypes[mediaType]; !ok {
			t.Fatalf("allowedProxyPhotoTypes missing %q", mediaType)
		}
	}
}

func TestSetupReportProblemUsesCentralPolicy(t *testing.T) {
	homeDir, err := os.UserHomeDir()
	if err != nil || strings.TrimSpace(homeDir) == "" {
		t.Skip("no user home directory available")
	}

	writeBundle := func(reportURL string) string {
		dir := t.TempDir()
		manifest := map[string]any{
			"schema":  "wgsextract.bundle/1",
			"id":      "wgs-extract",
			"name":    "WGS Extract",
			"version": "1.2.3",
			"pages":   []any{},
			"setup": map[string]any{
				"steps": []any{},
				"problemReport": map[string]any{
					"url":   reportURL,
					"field": "body",
				},
			},
		}
		raw, merr := json.Marshal(manifest)
		if merr != nil {
			t.Fatal(merr)
		}
		if werr := os.WriteFile(filepath.Join(dir, "manifest.json"), raw, 0o600); werr != nil {
			t.Fatal(werr)
		}
		return dir
	}

	postReport := func(tsURL string, client *http.Client, title, details string) *http.Response {
		t.Helper()
		payload, _ := json.Marshal(map[string]any{"title": title, "details": details})
		req, rerr := http.NewRequest(http.MethodPost, tsURL+"/api/setup/report-problem", bytes.NewReader(payload))
		if rerr != nil {
			t.Fatal(rerr)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp, derr := client.Do(req)
		if derr != nil {
			t.Fatal(derr)
		}
		return resp
	}

	// 1. Pending consent denies problem-report URL launch (403 network_disallowed).
	var opened []string
	var openMu sync.Mutex
	openRunner := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		openMu.Lock()
		defer openMu.Unlock()
		opened = append(opened, strings.Join(cmd.Args, " "))
		return nil
	}

	goodBundle := writeBundle("https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml")
	appSettingsPath := filepath.Join(t.TempDir(), "settings.json")
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          goodBundle,
		WorkspaceDir:        t.TempDir(),
		AppSettingsFilePath: appSettingsPath,
		AppVersion:          "0.99.0",
		OpenerLauncher:      openRunner,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	resp := postReport(ts.URL, ts.Client(), "Setup failed", "Path "+filepath.Join(homeDir, "secret.bam"))
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 on pending consent, got %d", resp.StatusCode)
	}

	// 2. Accepted network mode builds redacted GitHub URL and launches it.
	if uerr := srv.updateAppSettingsMap(func(m map[string]any) {
		m["networkConsent"] = "accepted"
		m["networkMode"] = "full"
	}); uerr != nil {
		t.Fatal(uerr)
	}
	resp = postReport(ts.URL, ts.Client(), "Setup failed", "Path "+filepath.Join(homeDir, "secret.bam"))
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on accepted network, got %d", resp.StatusCode)
	}
	openMu.Lock()
	if len(opened) != 1 {
		openMu.Unlock()
		t.Fatalf("expected 1 opener invocation, got %d", len(opened))
	}
	launched := opened[0]
	openMu.Unlock()
	if !strings.Contains(launched, "https://github.com/WGSExtract/wgsextract-cli/issues/new") {
		t.Fatalf("unexpected launched command: %s", launched)
	}
	decoded, _ := url.QueryUnescape(launched)
	if strings.Contains(decoded, homeDir) {
		t.Fatalf("expected home directory %q to be redacted in %q", homeDir, decoded)
	}
	if !strings.Contains(decoded, "~/secret.bam") && !strings.Contains(decoded, `~\secret.bam`) {
		t.Fatalf("expected redacted ~/secret.bam in %q", decoded)
	}

	// 3. Non-GitHub allowlist-violating problemReport URL is rejected with 404.
	badBundle := writeBundle("https://evil.example.com/issues/new")
	badSettings := filepath.Join(t.TempDir(), "settings.json")
	if werr := os.WriteFile(badSettings, []byte(`{"networkConsent":"accepted","networkMode":"full"}`), 0o600); werr != nil {
		t.Fatal(werr)
	}
	srvBad, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          badBundle,
		WorkspaceDir:        t.TempDir(),
		AppSettingsFilePath: badSettings,
		OpenerLauncher:      openRunner,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srvBad.Close()
	tsBad, _ := startDesktopTestServer(t, srvBad)

	resp = postReport(tsBad.URL, tsBad.Client(), "Bug", "Details")
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 for non-GitHub problemReport URL, got %d", resp.StatusCode)
	}
}

func TestBundleStateHealthGateConsentVersionMonotonic(t *testing.T) {
	bundleDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(bundleDir, "state.json"), []byte(`{"healthTasksAcknowledged":true}`), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:     testDesktopToken,
		BundleRoot:   bundleDir,
		WorkspaceDir: t.TempDir(),
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	migrated := srv.readBundleState(bundleDir)
	if parseHealthGateConsentVersion(migrated["healthTasksConsentVersion"]) != 1 || migrated["healthTasksAcknowledged"] != true {
		t.Fatalf("expected legacy migration to v1, got %+v", migrated)
	}

	upgraded, err := srv.saveBundleStatePatch(bundleDir, map[string]any{"healthTasksConsentVersion": 2}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if parseHealthGateConsentVersion(upgraded["healthTasksConsentVersion"]) != 2 || upgraded["healthTasksAcknowledged"] != true {
		t.Fatalf("expected upgrade to v2, got %+v", upgraded)
	}

	preserved, err := srv.saveBundleStatePatch(bundleDir, map[string]any{"healthTasksAcknowledged": false, "healthTasksConsentVersion": 0}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if parseHealthGateConsentVersion(preserved["healthTasksConsentVersion"]) != 2 || preserved["healthTasksAcknowledged"] != true {
		t.Fatalf("expected v2 to remain monotonic, got %+v", preserved)
	}
}
