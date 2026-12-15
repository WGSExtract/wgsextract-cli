package policy

import (
	"errors"
	"strings"
	"testing"
)

func TestSetupProblemReportRedactsHomeUsernameAndCapsURL(t *testing.T) {
	t.Parallel()
	resolved := Default()
	spec := SetupProblemReportSpec{
		URL:   "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&labels=bug",
		Field: "diagnostics",
	}
	winHome := strings.Join([]string{"C:", "Users", "Jane"}, `\`)
	winHomeSlashLower := strings.ToLower(strings.ReplaceAll(winHome, `\`, "/"))
	env := SetupProblemReportEnvironment{
		AppVersion:    "0.14.0",
		BundleVersion: "0.14.0",
		Platform:      "Windows_NT 10.0.26100 x64",
		Home:          winHome,
		User:          "Jane",
	}
	longTitle := "Setup failed for Jane at " + winHome + ": " + strings.Repeat("A", 300)
	details := "Cannot lock " + winHome + `\AppData\Local\WGSExtract-gui\runtime` + "\n" +
		winHomeSlashLower + "/x\n" +
		"owner JANE, Janet stays\n" +
		strings.Repeat("x", 20000) + "\nlast line"

	built, ok := resolved.BuildSetupProblemReportURL(spec, SetupProblem{
		Title:   longTitle,
		Details: details,
	}, env)
	if !ok {
		t.Fatalf("BuildSetupProblemReportURL failed for valid GitHub issues URL")
	}

	if built.Scheme != "https" || built.Hostname() != "github.com" || built.Path != "/WGSExtract/wgsextract-cli/issues/new" {
		t.Fatalf("unexpected base URL: %s", built.String())
	}
	if len(built.String()) > resolved.PrivacyRedaction.ProblemReport.MaxURLLength {
		t.Fatalf("URL length %d exceeds policy cap %d", len(built.String()), resolved.PrivacyRedaction.ProblemReport.MaxURLLength)
	}

	q := built.Query()
	if q.Get("template") != "bug_report.yml" || q.Get("labels") != "bug" {
		t.Fatalf("existing template/labels query params lost: %v", q)
	}

	title := q.Get("title")
	if len([]rune(title)) != resolved.PrivacyRedaction.ProblemReport.MaxTitleLength {
		t.Fatalf("title rune length = %d, want cap %d", len([]rune(title)), resolved.PrivacyRedaction.ProblemReport.MaxTitleLength)
	}
	if strings.Contains(strings.ToLower(title), "jane") {
		t.Fatalf("title leaked username/home path: %q", title)
	}
	if !strings.Contains(title, "<user>") || !strings.Contains(title, "~") {
		t.Fatalf("title missing redaction markers: %q", title)
	}

	diag := q.Get("diagnostics")
	if !strings.HasPrefix(diag, "App version: 0.14.0\nBundle version: 0.14.0\nSystem: Windows_NT 10.0.26100 x64\n") {
		t.Fatalf("unexpected diagnostics header: %q", diag[:min(len(diag), 120)])
	}
	if !strings.Contains(diag, `Cannot lock ~\AppData\Local\WGSExtract-gui\runtime`) {
		t.Fatalf("Windows backslash home path not redacted: %q", diag)
	}
	if !strings.Contains(diag, "~/x") {
		t.Fatalf("forward-slash home path not redacted: %q", diag)
	}
	if !strings.Contains(diag, "owner <user>, Janet stays") {
		t.Fatalf("whole-word username redaction drifted: %q", diag)
	}
	if !strings.Contains(diag, "[... trimmed ...]") || !strings.HasSuffix(diag, "last line") {
		t.Fatalf("middle-trimming lost marker or tail: %q", diag)
	}
}

func TestSetupProblemReportShortUsernameNotRedactedAndDefaultBodyField(t *testing.T) {
	t.Parallel()
	resolved := Default()
	shortHome := strings.Join([]string{"", "srv", "users", "al"}, "/")
	env := SetupProblemReportEnvironment{
		Home: shortHome,
		User: "al", // below min_username_length = 3
	}
	built, ok := resolved.BuildSetupProblemReportURL(
		SetupProblemReportSpec{URL: "https://github.com/o/r/issues/new"},
		SetupProblem{Title: "Error", Details: "Path " + shortHome + "/data and word al stay distinct"},
		env,
	)
	if !ok {
		t.Fatalf("BuildSetupProblemReportURL failed")
	}
	body := built.Query().Get("body")
	if !strings.Contains(body, "~/data") {
		t.Fatalf("home dir must still be redacted: %q", body)
	}
	if !strings.Contains(body, "word al stay") {
		t.Fatalf("short username below min_username_length must not be redacted: %q", body)
	}
}

func TestSetupProblemReportStrictGitHubURLAllowlist(t *testing.T) {
	t.Parallel()
	resolved := Default()
	invalidURLs := []string{
		"",
		"not a url",
		"http://github.com/WGSExtract/wgsextract-cli/issues/new",
		"https://example.com/WGSExtract/wgsextract-cli/issues/new",
		"https://github.com/WGSExtract/wgsextract-cli/pulls",
		"https://github.com/WGSExtract/issues/new",
		"https://github.com/WGSExtract/wgsextract-cli/issues/new/extra",
		"https://user@github.com/WGSExtract/wgsextract-cli/issues/new",
		"https://github.com:8443/WGSExtract/wgsextract-cli/issues/new",
		"https://github.com/WGSExtract/wgsextract-cli/issues/new#frag",
		"https://wgsextract.github.io/wgsextract-cli/installation.html",
	}
	for _, raw := range invalidURLs {
		if _, ok := resolved.ValidateProblemReportBaseURL(raw); ok {
			t.Fatalf("ValidateProblemReportBaseURL must reject %q", raw)
		}
		if _, ok := resolved.BuildSetupProblemReportURL(
			SetupProblemReportSpec{URL: raw},
			SetupProblem{Title: "t", Details: "d"},
			SetupProblemReportEnvironment{},
		); ok {
			t.Fatalf("BuildSetupProblemReportURL must reject %q", raw)
		}
	}
}

func TestAuthorizeAndBuildSetupProblemReportEnforcesExternalNetworkConsent(t *testing.T) {
	t.Parallel()
	resolved := Default()
	spec := SetupProblemReportSpec{
		URL:   "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml",
		Field: "diagnostics",
	}
	bobHome := strings.Join([]string{"", "srv", "users", "bob"}, "/")
	problem := SetupProblem{Title: "Setup failed", Details: "Path " + bobHome + "/work by bob"}
	env := SetupProblemReportEnvironment{Home: bobHome, User: "bob"}

	// Pending first-launch consent -> denied (offline by default).
	_, err := resolved.AuthorizeAndBuildSetupProblemReportURL(
		NetworkSettings{Consent: DesktopConsentPending, Mode: NetworkPreferenceFull, DetectedCost: NetworkCostUnconstrained},
		spec, problem, env,
	)
	if !errors.Is(err, ErrNetworkActivityDenied) {
		t.Fatalf("pending consent err = %v, want ErrNetworkActivityDenied", err)
	}

	// Accepted consent with network mode "off" -> denied.
	_, err = resolved.AuthorizeAndBuildSetupProblemReportURL(
		NetworkSettings{Consent: DesktopConsentAccepted, Mode: NetworkPreferenceOff, DetectedCost: NetworkCostUnconstrained},
		spec, problem, env,
	)
	if !errors.Is(err, ErrNetworkActivityDenied) {
		t.Fatalf("mode=off err = %v, want ErrNetworkActivityDenied", err)
	}

	// Accepted consent with invalid target URL -> ErrInvalidProblemReportURL.
	_, err = resolved.AuthorizeAndBuildSetupProblemReportURL(
		NetworkSettings{Consent: DesktopConsentAccepted, Mode: NetworkPreferenceLow},
		SetupProblemReportSpec{URL: "http://evil.example/issues/new"},
		problem, env,
	)
	if !errors.Is(err, ErrInvalidProblemReportURL) {
		t.Fatalf("invalid URL err = %v, want ErrInvalidProblemReportURL", err)
	}

	// Accepted consent + low mode -> succeeds and redacts.
	built, err := resolved.AuthorizeAndBuildSetupProblemReportURL(
		NetworkSettings{Consent: DesktopConsentAccepted, Mode: NetworkPreferenceLow},
		spec, problem, env,
	)
	if err != nil {
		t.Fatalf("accepted + low unexpected error: %v", err)
	}
	diag := built.Query().Get("diagnostics")
	if strings.Contains(diag, bobHome) || strings.Contains(diag, "bob") {
		t.Fatalf("authorized report leaked home/user: %q", diag)
	}
	if !strings.Contains(diag, "~/work") || !strings.Contains(diag, "<user>") {
		t.Fatalf("authorized report missing expected redactions: %q", diag)
	}
}
