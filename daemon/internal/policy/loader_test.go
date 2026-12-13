package policy_test

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func TestLoadDefaultAndCanonicalValues(t *testing.T) {
	resolved, err := policy.LoadDefault(policy.Options{
		PolicyRegion: "default",
		Locale:       "en",
	})
	if err != nil {
		t.Fatalf("LoadDefault(default, en) failed: %v", err)
	}
	if len(resolved.Digest) != 64 {
		t.Fatalf("expected 64-char SHA-256 digest, got %q (len=%d)", resolved.Digest, len(resolved.Digest))
	}
	if resolved.Region.RegionCode != policy.RegionDefault {
		t.Fatalf("got region %q, want %q", resolved.Region.RegionCode, policy.RegionDefault)
	}
	if resolved.Region.ClinicalLabAccreditation != "accredited clinical laboratory" {
		t.Fatalf("unexpected default lab wording: %q", resolved.Region.ClinicalLabAccreditation)
	}
	if strings.Contains(resolved.ResolvedDisclaimers["confidence"], "CLIA/CAP") {
		t.Fatalf("default confidence disclaimer must stay region-neutral, got: %q", resolved.ResolvedDisclaimers["confidence"])
	}
	if !strings.Contains(resolved.ResolvedDisclaimers["confidence"], "accredited clinical laboratory") {
		t.Fatalf("default confidence disclaimer missing neutral lab wording: %q", resolved.ResolvedDisclaimers["confidence"])
	}

	// Owner-approved call 2: HealthGate consent_version + narrow scope (#2652).
	if resolved.Clinical.HealthGate.ConsentVersion < 1 {
		t.Fatalf("expected positive HealthGate consent_version, got %d", resolved.Clinical.HealthGate.ConsentVersion)
	}
	for _, task := range resolved.Clinical.HealthGate.GatedTasks {
		if task == "panel-audit" || task == "roh" {
			t.Fatalf("task %q must remain ungated per #2652 narrow scope", task)
		}
	}

	// Owner-approved call 4: YFull + HRAS + FTDNA lineage templates.
	if len(resolved.NetworkLinks.LineageLinks.YTemplates) != 3 || len(resolved.NetworkLinks.LineageLinks.MtTemplates) != 3 {
		t.Fatalf("expected 3 Y and 3 mtDNA lineage templates (YFull, HRAS, FTDNA)")
	}

	// Owner-approved call 5: ancestry licence aligned with rights.json.
	ancestry := resolved.Licenses.ResourceLicenses["ancestry"]
	if !strings.Contains(ancestry.License, "derived components unspecified") {
		t.Fatalf("ancestry licence drifted from rights.json: %q", ancestry.License)
	}

	// Owner-approved call 6: wgse.bio only, zero wgsextract.github.io.
	for _, url := range resolved.NetworkLinks.LearnDocAllowlist {
		if strings.Contains(url, "wgsextract.github.io") {
			t.Fatalf("stale wgsextract.github.io host found in allowlist: %s", url)
		}
	}
	if resolved.NetworkLinks.Docs.SiteBaseURL != "https://wgse.bio/wgsextract-cli" {
		t.Fatalf("unexpected site base URL: %q", resolved.NetworkLinks.Docs.SiteBaseURL)
	}

	// Owner-approved call 7: Y-DNA block_unless_forced vs warn_only asymmetry.
	if len(resolved.Protection.YDnaSexGate.BlockUnlessForcedCommands) != 3 {
		t.Fatalf("expected 3 block_unless_forced commands, got %v", resolved.Protection.YDnaSexGate.BlockUnlessForcedCommands)
	}
	if len(resolved.Protection.YDnaSexGate.WarnOnlyTargets) != 2 {
		t.Fatalf("expected 2 warn_only extract targets, got %v", resolved.Protection.YDnaSexGate.WarnOnlyTargets)
	}

	// Owner-approved call 8: Cohort minimums 21/10/10/0.09.
	cd := resolved.Protection.CohortDisclosure
	if cd.MinSamples != 21 || cd.MinAlleleCount != 10 || cd.MinCarriers != 10 || cd.MinRelatedness != 0.09 {
		t.Fatalf("unexpected cohort disclosure minimums: %+v", cd)
	}

	// Owner-approved call 9: Auth limits 8 / 5 per 15m / 30d / 64.
	auth := resolved.Limits.Auth
	if auth.MinRemotePasswordLength != 8 || auth.MaxAttemptsPerIP != 5 ||
		auth.RateLimitWindowSeconds != 900 || auth.SessionLifetimeSeconds != 2592000 ||
		auth.MaxActiveSessions != 64 {
		t.Fatalf("unexpected auth limits: %+v", auth)
	}
}

func TestRegionAndLocaleCascade(t *testing.T) {
	cases := []struct {
		region       string
		locale       string
		wantRegion   policy.RegionCode
		wantLocale   policy.LocaleCode
		wantContains string
	}{
		{"default", "en", policy.RegionDefault, policy.LocaleEN, "accredited clinical laboratory before"},
		{"US", "en", policy.RegionUS, policy.LocaleEN, "CLIA/CAP-certified"},
		{"EU", "de", policy.RegionEU, policy.LocaleDE, "ISO 15189-accredited"},
		{"GB", "en", policy.RegionGB, policy.LocaleEN, "UKAS / ISO 15189-accredited"},
	}

	seenDigests := make(map[string]struct{}, len(cases))
	for _, tc := range cases {
		p, err := policy.LoadDefault(policy.Options{
			PolicyRegion: tc.region,
			Locale:       tc.locale,
		})
		if err != nil {
			t.Fatalf("LoadDefault(%s, %s) failed: %v", tc.region, tc.locale, err)
		}
		if p.Region.RegionCode != tc.wantRegion {
			t.Errorf("(%s, %s) region = %q, want %q", tc.region, tc.locale, p.Region.RegionCode, tc.wantRegion)
		}
		if p.Locale != tc.wantLocale {
			t.Errorf("(%s, %s) locale = %q, want %q", tc.region, tc.locale, p.Locale, tc.wantLocale)
		}
		conf := p.ResolvedDisclaimers["confidence"]
		if !strings.Contains(conf, tc.wantContains) {
			t.Errorf("(%s, %s) confidence disclaimer %q missing %q", tc.region, tc.locale, conf, tc.wantContains)
		}
		if _, dup := seenDigests[p.Digest]; dup {
			t.Errorf("expected distinct digest for (%s, %s), got duplicate %s", tc.region, tc.locale, p.Digest)
		}
		seenDigests[p.Digest] = struct{}{}

		// Determinism check.
		p2, err := policy.LoadDefault(policy.Options{PolicyRegion: tc.region, Locale: tc.locale})
		if err != nil {
			t.Fatalf("second LoadDefault(%s, %s) failed: %v", tc.region, tc.locale, err)
		}
		if p.Digest != p2.Digest {
			t.Errorf("non-deterministic digest for (%s, %s): %s != %s", tc.region, tc.locale, p.Digest, p2.Digest)
		}
	}
}

func TestOfflineRegionDetectionAndOverrides(t *testing.T) {
	cases := []struct {
		localeTag string
		override  string
		want      policy.RegionCode
		wantErr   bool
	}{
		{"en_US.UTF-8", "", policy.RegionUS, false},
		{"en-GB", "", policy.RegionGB, false},
		{"de_DE.UTF-8", "", policy.RegionEU, false},
		{"fr-FR", "", policy.RegionEU, false},
		{"zh-Hans-CN", "", policy.RegionDefault, false},
		{"pt_BR.UTF-8", "", policy.RegionDefault, false},
		{"C", "", policy.RegionDefault, false},
		{"en_US.UTF-8", "GB", policy.RegionGB, false},
		{"en_US.UTF-8", "DE", policy.RegionEU, false},
		{"en_US.UTF-8", "default", policy.RegionDefault, false},
		{"en_US.UTF-8", "MARS", "", true},
	}

	for _, tc := range cases {
		got, err := policy.DetectRegion(tc.localeTag, tc.override)
		if tc.wantErr {
			if err == nil {
				t.Errorf("DetectRegion(%q, %q) expected error, got %q", tc.localeTag, tc.override, got)
			}
			continue
		}
		if err != nil {
			t.Errorf("DetectRegion(%q, %q) unexpected error: %v", tc.localeTag, tc.override, err)
			continue
		}
		if got != tc.want {
			t.Errorf("DetectRegion(%q, %q) = %q, want %q", tc.localeTag, tc.override, got, tc.want)
		}
	}
}

func TestLoadFromEmbeddedFSWithRegionalCohortFloor(t *testing.T) {
	dir, err := policy.DefaultPolicyDir()
	if err != nil {
		t.Fatalf("DefaultPolicyDir: %v", err)
	}
	memFS := fstest.MapFS{}
	err = filepath.WalkDir(dir, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() || !strings.HasSuffix(d.Name(), ".json") {
			return nil
		}
		rel, err := filepath.Rel(dir, path)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if strings.HasPrefix(rel, "schemas/") {
			return nil
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		memFS[rel] = &fstest.MapFile{Data: data}
		return nil
	})
	if err != nil {
		t.Fatalf("WalkDir: %v", err)
	}

	// Inject a stricter EU regional cohort floor into the in-memory embedded FS.
	memFS["regions/EU.json"] = &fstest.MapFile{
		Data: []byte(`{
  "schema_version": 1,
  "kind": "region",
  "region_code": "EU",
  "clinical_lab_accreditation": "ISO 15189-accredited",
  "clinical_lab_example": "ISO 15189-accredited",
  "cohort_disclosure_floor": {
    "min_samples": 30,
    "min_allele_count": 15,
    "min_carriers": null,
    "min_relatedness": 0.12
  }
}`),
	}

	resolved, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "EU", Locale: "de"})
	if err != nil {
		t.Fatalf("LoadFromFS failed: %v", err)
	}
	cd := resolved.Protection.CohortDisclosure
	if cd.MinSamples != 30 || cd.MinAlleleCount != 15 || cd.MinCarriers != 10 || cd.MinRelatedness != 0.12 {
		t.Fatalf("expected regional floor (30, 15, 10, 0.12), got %+v", cd)
	}
}

type paritySnapshot struct {
	Region               string `json:"region"`
	Locale               string `json:"locale"`
	Digest               string `json:"digest"`
	CanonicalJSON        string `json:"canonical_json"`
	ConfidenceDisclaimer string `json:"confidence_disclaimer"`
	HealthGateTitle      string `json:"health_gate_title"`
	HealthGateVersion    int    `json:"health_gate_version"`
	AncestryLicense      string `json:"ancestry_license"`
	MinSamples           int    `json:"min_samples"`
	MinPasswordLength    int    `json:"min_password_length"`
}

// TestCrossLayerParityDump emits deterministic snapshots for Python/TS parity tests when
// WGSE_POLICY_PARITY_DUMP=1 is set.
func TestCrossLayerParityDump(t *testing.T) {
	if os.Getenv("WGSE_POLICY_PARITY_DUMP") != "1" {
		return
	}
	pairs := []struct {
		region string
		locale string
	}{
		{"default", "en"},
		{"US", "en"},
		{"EU", "de"},
		{"GB", "en"},
	}
	snapshots := make([]paritySnapshot, 0, len(pairs))
	for _, pair := range pairs {
		resolved, err := policy.LoadDefault(policy.Options{
			PolicyRegion: pair.region,
			Locale:       pair.locale,
		})
		if err != nil {
			t.Fatalf("LoadDefault(%s, %s): %v", pair.region, pair.locale, err)
		}
		canonical, err := policy.CanonicalJSON(resolved)
		if err != nil {
			t.Fatalf("CanonicalJSON(%s, %s): %v", pair.region, pair.locale, err)
		}
		snapshots = append(snapshots, paritySnapshot{
			Region:               string(resolved.Region.RegionCode),
			Locale:               string(resolved.Locale),
			Digest:               resolved.Digest,
			CanonicalJSON:        string(canonical),
			ConfidenceDisclaimer: resolved.ResolvedDisclaimers["confidence"],
			HealthGateTitle:      resolved.ResolvedTexts[resolved.Clinical.HealthGate.TitleTextKey],
			HealthGateVersion:    resolved.Clinical.HealthGate.ConsentVersion,
			AncestryLicense:      resolved.Licenses.ResourceLicenses["ancestry"].License,
			MinSamples:           resolved.Protection.CohortDisclosure.MinSamples,
			MinPasswordLength:    resolved.Limits.Auth.MinRemotePasswordLength,
		})
	}
	encoded, err := json.Marshal(snapshots)
	if err != nil {
		t.Fatalf("marshal parity snapshots: %v", err)
	}
	fmt.Printf("POLICY_PARITY_JSON=%s\n", string(encoded))
}
