package auth

import (
	"net/http"
	"strconv"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func TestAuthConstantsMatchCentralPolicy(t *testing.T) {
	resolved := policy.Default()
	authLimits := resolved.Limits.Auth
	remotePolicy := resolved.PrivacyRedaction.RemoteSession

	if MinRemotePasswordLength != authLimits.MinRemotePasswordLength {
		t.Fatalf("MinRemotePasswordLength = %d, want %d", MinRemotePasswordLength, authLimits.MinRemotePasswordLength)
	}
	if MaxRemotePasswordLength != authLimits.MaxRemotePasswordLength {
		t.Fatalf("MaxRemotePasswordLength = %d, want %d", MaxRemotePasswordLength, authLimits.MaxRemotePasswordLength)
	}
	if defaultScryptLN != authLimits.ScryptLN ||
		defaultScryptR != authLimits.ScryptR ||
		defaultScryptP != authLimits.ScryptP ||
		scryptKeyLen != authLimits.ScryptKeyLen ||
		scryptSaltLen != authLimits.ScryptSaltLen {
		t.Fatalf("scrypt params drifted from central policy")
	}

	wantMode, err := strconv.ParseUint(authLimits.CredentialFileModeOctal, 8, 32)
	if err != nil {
		t.Fatalf("parse policy credential_file_mode_octal: %v", err)
	}
	if uint64(credentialFileMode) != wantMode {
		t.Fatalf("credentialFileMode = %#o, want %#o", credentialFileMode, wantMode)
	}

	if APITokenHeader != authLimits.APITokenHeader {
		t.Fatalf("APITokenHeader = %q, want %q", APITokenHeader, authLimits.APITokenHeader)
	}
	if RemoteSessionCookie != authLimits.RemoteSessionCookie {
		t.Fatalf("RemoteSessionCookie = %q, want %q", RemoteSessionCookie, authLimits.RemoteSessionCookie)
	}
	if minimumAPITokenLength != authLimits.MinAPITokenLength {
		t.Fatalf("minimumAPITokenLength = %d, want %d", minimumAPITokenLength, authLimits.MinAPITokenLength)
	}
	if ContentSecurityPolicy != resolved.Limits.CSP.App {
		t.Fatalf("ContentSecurityPolicy drifted from central policy")
	}

	if len(allowedPhotoMediaTypes) != len(resolved.Limits.PersonPhoto.AllowedMediaTypes) {
		t.Fatalf("allowedPhotoMediaTypes len = %d, want %d", len(allowedPhotoMediaTypes), len(resolved.Limits.PersonPhoto.AllowedMediaTypes))
	}
	for _, mediaType := range resolved.Limits.PersonPhoto.AllowedMediaTypes {
		if _, ok := allowedPhotoMediaTypes[mediaType]; !ok {
			t.Fatalf("missing photo media type %q from central policy", mediaType)
		}
	}

	if sessionLifetime != time.Duration(authLimits.SessionLifetimeSeconds)*time.Second ||
		defaultRateLimitWindow != time.Duration(authLimits.RateLimitWindowSeconds)*time.Second ||
		defaultMaxAttemptsPerIP != authLimits.MaxAttemptsPerIP ||
		defaultMaxGlobalAttempts != authLimits.MaxGlobalAttempts ||
		maxActiveSessions != authLimits.MaxActiveSessions ||
		lastSeenPersistInterval != time.Duration(authLimits.LastSeenPersistIntervalSeconds)*time.Second {
		t.Fatalf("session limits drifted from central policy")
	}

	for _, exact := range remotePolicy.AllowedGetExact {
		if !IsRemoteSessionAllowedRoute(http.MethodGet, exact) {
			t.Fatalf("GET %q should be allowed by central remote_session policy", exact)
		}
	}
	for _, exact := range remotePolicy.AllowedPostExact {
		if !IsRemoteSessionAllowedRoute(http.MethodPost, exact) {
			t.Fatalf("POST %q should be allowed by central remote_session policy", exact)
		}
	}
	if IsRemoteSessionAllowedRoute(http.MethodDelete, "/api/next/jobs/job-1") {
		t.Fatal("DELETE must never be allowed on remote sessions")
	}

	suppressed := RemoteAccessSuppressedError()
	if suppressed.Code != remotePolicy.SuppressedCode {
		t.Fatalf("suppressed code = %q, want %q", suppressed.Code, remotePolicy.SuppressedCode)
	}
	wantMsg := resolved.ResolvedTexts[remotePolicy.SuppressedTextKey]
	if suppressed.Message != wantMsg {
		t.Fatalf("suppressed message = %q, want %q", suppressed.Message, wantMsg)
	}
}
