package server

import (
	"fmt"
	"strconv"
	"strings"
	"testing"
	"time"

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
