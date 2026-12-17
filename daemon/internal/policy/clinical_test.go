package policy_test

import (
	"errors"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func TestClinicalDisclaimerRegionalResolution(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name              string
		region            string
		locale            string
		wantRegion        policy.RegionCode
		wantLocale        policy.LocaleCode
		wantAccreditation string
		wantContains      string
		wantNotContains   string
	}{
		{
			name:              "default neutral",
			region:            "default",
			locale:            "en",
			wantRegion:        policy.RegionDefault,
			wantLocale:        policy.LocaleEN,
			wantAccreditation: "accredited clinical laboratory",
			wantContains:      "accredited clinical laboratory before acting on it.",
			wantNotContains:   "CLIA/CAP",
		},
		{
			name:              "US overlay",
			region:            "US",
			locale:            "en",
			wantRegion:        policy.RegionUS,
			wantLocale:        policy.LocaleEN,
			wantAccreditation: "CLIA/CAP-certified",
			wantContains:      "CLIA/CAP-certified",
			wantNotContains:   "ISO 15189",
		},
		{
			name:              "EU overlay in English",
			region:            "EU",
			locale:            "en",
			wantRegion:        policy.RegionEU,
			wantLocale:        policy.LocaleEN,
			wantAccreditation: "ISO 15189-accredited",
			wantContains:      "ISO 15189-accredited",
			wantNotContains:   "CLIA/CAP",
		},
		{
			name:              "EU overlay in German via OS locale",
			region:            "",
			locale:            "de_DE.UTF-8",
			wantRegion:        policy.RegionEU,
			wantLocale:        policy.LocaleDE,
			wantAccreditation: "ISO 15189-accredited",
			wantContains:      "akkreditierten klinischen Labor",
			wantNotContains:   "CLIA/CAP",
		},
		{
			name:              "GB overlay via OS locale",
			region:            "",
			locale:            "en-GB",
			wantRegion:        policy.RegionGB,
			wantLocale:        policy.LocaleEN,
			wantAccreditation: "UKAS / ISO 15189-accredited",
			wantContains:      "UKAS / ISO 15189-accredited",
			wantNotContains:   "CLIA/CAP",
		},
		{
			name:              "explicit override beats OS locale",
			region:            "GB",
			locale:            "en_US.UTF-8",
			wantRegion:        policy.RegionGB,
			wantLocale:        policy.LocaleEN,
			wantAccreditation: "UKAS / ISO 15189-accredited",
			wantContains:      "UKAS / ISO 15189-accredited",
			wantNotContains:   "CLIA/CAP",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			resolved, err := policy.ResolveFor(tc.region, tc.locale)
			if err != nil {
				t.Fatalf("ResolveFor(%q, %q) failed: %v", tc.region, tc.locale, err)
			}
			if resolved.Region.RegionCode != tc.wantRegion {
				t.Fatalf("region = %q, want %q", resolved.Region.RegionCode, tc.wantRegion)
			}
			if resolved.Locale != tc.wantLocale {
				t.Fatalf("locale = %q, want %q", resolved.Locale, tc.wantLocale)
			}
			if resolved.ClinicalLabAccreditation() != tc.wantAccreditation {
				t.Fatalf("accreditation = %q, want %q", resolved.ClinicalLabAccreditation(), tc.wantAccreditation)
			}
			conf := resolved.ConfidenceDisclaimer()
			if !strings.Contains(conf, tc.wantContains) {
				t.Fatalf("confidence disclaimer %q missing %q", conf, tc.wantContains)
			}
			if strings.Contains(conf, tc.wantNotContains) {
				t.Fatalf("confidence disclaimer %q unexpectedly contains %q", conf, tc.wantNotContains)
			}
			direct, err := policy.ResolveClinicalDisclaimer(policy.DisclaimerConfidence, tc.region, tc.locale)
			if err != nil {
				t.Fatalf("ResolveClinicalDisclaimer failed: %v", err)
			}
			if direct != conf {
				t.Fatalf("direct disclaimer %q != method %q", direct, conf)
			}
			mito := resolved.MitochondrialAdvisory()
			if tc.region == "default" && strings.Contains(mito, "CLIA/CAP") {
				t.Fatalf("default mitochondrial advisory must not contain CLIA/CAP: %q", mito)
			}
			if tc.region == "US" && !strings.Contains(mito, "CLIA/CAP-certified") {
				t.Fatalf("US mitochondrial advisory missing CLIA/CAP-certified: %q", mito)
			}
		})
	}
}

func TestClinicalDisclaimerErrorsAndOptIn(t *testing.T) {
	t.Parallel()

	p := policy.Default()
	if !p.ClinicalDisclaimerRequiresOptIn(policy.DisclaimerACMG) {
		t.Fatalf("expected acmg disclaimer to require opt-in")
	}
	rule, ok := p.ClinicalDisclaimerRule(policy.DisclaimerACMG)
	if !ok || rule.OptInCLIFlag != "--research-acmg" || rule.OptInAPIField != "research_acmg" {
		t.Fatalf("unexpected acmg rule: %+v (ok=%v)", rule, ok)
	}
	if p.ClinicalDisclaimerRequiresOptIn(policy.DisclaimerConfidence) {
		t.Fatalf("confidence disclaimer should not require opt-in")
	}
	if _, err := p.RequireClinicalDisclaimer("nonexistent_id"); !errors.Is(err, policy.ErrUnknownClinicalDisclaimer) {
		t.Fatalf("expected ErrUnknownClinicalDisclaimer, got %v", err)
	}
	if _, err := policy.ResolveFor("MARS", "en"); err == nil {
		t.Fatalf("expected invalid policy_region override to fail closed")
	}
	if _, err := policy.ResolveFor("", "../../etc/passwd"); err == nil {
		t.Fatalf("expected malformed locale tag to fail closed")
	}
}

func TestHealthGateTaskOpLookupAndConsentVersioning(t *testing.T) {
	t.Parallel()

	p := policy.Default()
	for _, taskID := range []string{"personal-report", "report-changes", "medicines", "pgs"} {
		if !p.IsHealthGatedTask(taskID) {
			t.Fatalf("expected %q to be health-gated", taskID)
		}
	}
	for _, op := range []string{"report/make", "report/diff", "health/pgx", "annotate/pharmgkb", "health/pgs"} {
		if !p.IsHealthGatedOp(op) {
			t.Fatalf("expected op %q to be health-gated", op)
		}
	}
	// Owner-approved call #2: panel-audit and roh remain ungated in advanced group.
	for _, taskID := range []string{"panel-audit", "roh"} {
		if p.IsHealthGatedTask(taskID) {
			t.Fatalf("task %q must remain ungated", taskID)
		}
		if !p.IsUngatedAdvancedTask(taskID) {
			t.Fatalf("task %q should be recorded as ungated_advanced_tasks", taskID)
		}
	}
	for _, op := range []string{"health/panel/audit", "health/panel/check", "ancestry/roh", "inspect"} {
		if p.IsHealthGatedOp(op) {
			t.Fatalf("op %q must not be health-gated", op)
		}
	}

	version := p.HealthGateConsentVersion()
	if version < 1 {
		t.Fatalf("expected positive consent_version, got %d", version)
	}
	if p.HealthGateStorageKey() != "wgse-next-health-acknowledged" {
		t.Fatalf("unexpected storage key %q", p.HealthGateStorageKey())
	}
	if p.HealthGateAcknowledged(0) {
		t.Fatalf("version 0 must not satisfy consent_version %d", version)
	}
	if !p.HealthGateAcknowledged(version) || !p.HealthGateAcknowledged(version+1) {
		t.Fatalf("versions >= %d must satisfy HealthGate consent_version", version)
	}

	texts := p.HealthGateTexts()
	if texts.Title == "" || texts.Body == "" || texts.Once == "" || texts.Acknowledge == "" {
		t.Fatalf("incomplete default HealthGate texts: %+v", texts)
	}
	dePolicy, err := policy.ResolveFor("EU", "de")
	if err != nil {
		t.Fatalf("ResolveFor(EU, de) failed: %v", err)
	}
	deTexts := dePolicy.HealthGateTexts()
	if deTexts.Title == texts.Title || !strings.Contains(deTexts.Title, "Gesundheitsaufgaben") {
		t.Fatalf("expected German HealthGate title, got %q", deTexts.Title)
	}
}

func TestResolveForConcurrentAccess(t *testing.T) {
	t.Parallel()

	pairs := [][2]string{
		{"default", "en"},
		{"US", "en"},
		{"EU", "de"},
		{"GB", "en"},
		{"EU", "fr"},
		{"default", "pt-BR"},
	}
	var wg sync.WaitGroup
	for i := 0; i < 24; i++ {
		pair := pairs[i%len(pairs)]
		wg.Add(1)
		go func(region, locale string) {
			defer wg.Done()
			resolved, err := policy.ResolveFor(region, locale)
			if err != nil {
				t.Errorf("ResolveFor(%q, %q) failed: %v", region, locale, err)
				return
			}
			if resolved.ConfidenceDisclaimer() == "" {
				t.Errorf("empty confidence disclaimer for (%q, %q)", region, locale)
			}
		}(pair[0], pair[1])
	}
	wg.Wait()
}
