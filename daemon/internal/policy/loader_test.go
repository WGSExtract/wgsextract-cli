package policy_test

import (
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"testing/fstest"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	embeddedJSONOnce  sync.Once
	embeddedJSONFiles map[string][]byte
	embeddedJSONErr   error
)

func cloneEmbeddedMapFS(t *testing.T) fstest.MapFS {
	t.Helper()
	embeddedJSONOnce.Do(func() {
		files := map[string][]byte{}
		embeddedJSONErr = fs.WalkDir(policy.EmbeddedFS(), ".", func(p string, d fs.DirEntry, walkErr error) error {
			if walkErr != nil {
				return walkErr
			}
			if d.IsDir() || !strings.HasSuffix(d.Name(), ".json") {
				return nil
			}
			data, err := fs.ReadFile(policy.EmbeddedFS(), p)
			if err != nil {
				return err
			}
			files[p] = data
			return nil
		})
		embeddedJSONFiles = files
	})
	if embeddedJSONErr != nil {
		t.Fatalf("cloneEmbeddedMapFS: %v", embeddedJSONErr)
	}
	memFS := make(fstest.MapFS, len(embeddedJSONFiles))
	for p, data := range embeddedJSONFiles {
		memFS[p] = &fstest.MapFile{Data: data}
	}
	return memFS
}

func writeConflictingPolicyTree(t *testing.T, targetDir string) {
	t.Helper()
	err := fs.WalkDir(policy.EmbeddedFS(), ".", func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() || !strings.HasSuffix(d.Name(), ".json") {
			return nil
		}
		data, err := fs.ReadFile(policy.EmbeddedFS(), p)
		if err != nil {
			return err
		}
		if p == "defaults/privacy_redaction.json" {
			data = []byte(strings.Replace(string(data), `"redact_username": true`, `"redact_username": false`, 1))
		}
		if p == "defaults/protection.json" {
			data = []byte(strings.Replace(string(data), `"min_samples": 21`, `"min_samples": 999`, 1))
		}
		outPath := filepath.Join(targetDir, filepath.FromSlash(p))
		if err := os.MkdirAll(filepath.Dir(outPath), 0o755); err != nil {
			return err
		}
		return os.WriteFile(outPath, data, 0o600)
	})
	if err != nil {
		t.Fatalf("writeConflictingPolicyTree: %v", err)
	}
}

func TestLoadDefaultAndCanonicalValues(t *testing.T) {
	t.Parallel()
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

	// Owner-approved call 4: YFull + HRAS + FTDNA + TheYtree Y lineage templates,
	// and YFull + HRAS + FTDNA mtDNA lineage templates.
	if len(resolved.NetworkLinks.LineageLinks.YTemplates) != 5 || len(resolved.NetworkLinks.LineageLinks.MtTemplates) != 6 {
		t.Fatalf("expected 5 Y (YFull, HRAS, FTDNA, TheYtree, ISOGG) and 6 mtDNA lineage templates (YFull, HRAS, FTDNA, PhyloTree, mitoLEAF, TheYtree)")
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

func TestLoadDefaultIgnoresConflictingWorkingDirectoryPolicy(t *testing.T) {
	canonical, err := policy.LoadDefault(policy.Options{PolicyRegion: "default", Locale: "en"})
	if err != nil {
		t.Fatalf("canonical LoadDefault failed: %v", err)
	}

	tmpDir := t.TempDir()
	conflictingDir := filepath.Join(tmpDir, "policy")
	writeConflictingPolicyTree(t, conflictingDir)

	// Confirm the conflicting tree is valid when explicitly loaded via LoadFromDir.
	explicit, err := policy.LoadFromDir(conflictingDir, policy.Options{PolicyRegion: "default", Locale: "en"})
	if err != nil {
		t.Fatalf("LoadFromDir(conflictingDir) failed: %v", err)
	}
	if explicit.PrivacyRedaction.ProblemReport.RedactUsername {
		t.Fatalf("expected conflicting tree to disable redact_username")
	}
	if explicit.Protection.CohortDisclosure.MinSamples != 999 {
		t.Fatalf("expected conflicting tree min_samples=999, got %d", explicit.Protection.CohortDisclosure.MinSamples)
	}

	// Running from tmpDir with ./policy present must STILL load the embedded canonical policy.
	t.Chdir(tmpDir)
	fromDefault, err := policy.LoadDefault(policy.Options{PolicyRegion: "default", Locale: "en"})
	if err != nil {
		t.Fatalf("LoadDefault from dir with conflicting ./policy failed: %v", err)
	}
	if fromDefault.Digest != canonical.Digest {
		t.Fatalf("LoadDefault was influenced by ./policy: got digest %s, want %s", fromDefault.Digest, canonical.Digest)
	}
	if !fromDefault.PrivacyRedaction.ProblemReport.RedactUsername || fromDefault.Protection.CohortDisclosure.MinSamples != 21 {
		t.Fatalf("LoadDefault returned conflicting values instead of embedded canonical defaults")
	}
}

func TestBuiltBinaryOutsideCheckoutIgnoresConflictingWorkingDirectoryPolicy(t *testing.T) {
	t.Parallel()
	if os.Getenv("WGSE_POLICY_SUBPROCESS_CHECK") == "1" {
		resolved, err := policy.LoadDefault(policy.Options{PolicyRegion: "default", Locale: "en"})
		if err != nil {
			t.Fatalf("subprocess LoadDefault failed: %v", err)
		}
		if !resolved.PrivacyRedaction.ProblemReport.RedactUsername || resolved.Protection.CohortDisclosure.MinSamples != 21 {
			t.Fatalf("subprocess LoadDefault trusted working directory policy: redact=%v min_samples=%d",
				resolved.PrivacyRedaction.ProblemReport.RedactUsername,
				resolved.Protection.CohortDisclosure.MinSamples,
			)
		}
		fmt.Printf("EMBEDDED_DIGEST=%s\n", resolved.Digest)
		return
	}

	canonical := cachedDefaultPolicy(t)

	outsideDir := t.TempDir()
	writeConflictingPolicyTree(t, filepath.Join(outsideDir, "policy"))

	// Execute this compiled test binary from outsideDir (outside the checkout) with a conflicting ./policy.
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	cmd := exec.Command(exe, "-test.v", "-test.run=^TestBuiltBinaryOutsideCheckoutIgnoresConflictingWorkingDirectoryPolicy$")
	cmd.Dir = outsideDir
	cmd.Env = append(os.Environ(), "WGSE_POLICY_SUBPROCESS_CHECK=1")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("compiled binary outside checkout failed: %v\n%s", err, string(out))
	}
	wantLine := "EMBEDDED_DIGEST=" + canonical.Digest
	if !strings.Contains(string(out), wantLine) {
		t.Fatalf("expected %q in subprocess output, got:\n%s", wantLine, string(out))
	}
}

func TestRegionAndLocaleCascade(t *testing.T) {
	t.Parallel()
	type cascadeCase struct {
		region       string
		locale       string
		wantRegion   policy.RegionCode
		wantLocale   policy.LocaleCode
		wantContains string
	}
	cases := []cascadeCase{
		{"default", "en", policy.RegionDefault, policy.LocaleEN, "accredited clinical laboratory before"},
		{"US", "en", policy.RegionUS, policy.LocaleEN, "CLIA/CAP-certified"},
		{"EU", "de", policy.RegionEU, policy.LocaleDE, "ISO 15189-accredited"},
		{"GB", "en", policy.RegionGB, policy.LocaleEN, "UKAS / ISO 15189-accredited"},
	}

	type caseResult struct {
		p, p2     *policy.ResolvedPolicy
		err, err2 error
	}
	results := make([]caseResult, len(cases))
	var wg sync.WaitGroup
	for i, tc := range cases {
		wg.Add(1)
		go func(idx int, c cascadeCase) {
			defer wg.Done()
			p, err := policy.LoadDefault(policy.Options{
				PolicyRegion: c.region,
				Locale:       c.locale,
			})
			p2, err2 := policy.LoadDefault(policy.Options{
				PolicyRegion: c.region,
				Locale:       c.locale,
			})
			results[idx] = caseResult{p: p, p2: p2, err: err, err2: err2}
		}(i, tc)
	}
	wg.Wait()

	seenDigests := make(map[string]struct{}, len(cases))
	for i, tc := range cases {
		res := results[i]
		if res.err != nil {
			t.Fatalf("LoadDefault(%s, %s) failed: %v", tc.region, tc.locale, res.err)
		}
		p := res.p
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
		if res.err2 != nil {
			t.Fatalf("second LoadDefault(%s, %s) failed: %v", tc.region, tc.locale, res.err2)
		}
		if p.Digest != res.p2.Digest {
			t.Errorf("non-deterministic digest for (%s, %s): %s != %s", tc.region, tc.locale, p.Digest, res.p2.Digest)
		}
	}
}

func TestOfflineRegionDetectionAndLocaleValidation(t *testing.T) {
	t.Parallel()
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
		{"../../etc/passwd", "", "", true},
		{"en_US.UTF-8", "../../etc/passwd", "", true},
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

	validLocales := []struct {
		raw  string
		want policy.LocaleCode
	}{
		{"", policy.LocaleEN},
		{"C", policy.LocaleEN},
		{"POSIX", policy.LocaleEN},
		{"C.UTF-8", policy.LocaleEN},
		{"en_US.UTF-8", policy.LocaleEN},
		{"de_AT.UTF-8", policy.LocaleDE},
		{"de_DE@euro", policy.LocaleDE},
		{"fr-CA", policy.LocaleFR},
		{"pt_BR.UTF-8", policy.LocalePtBR},
		{"pt-PT", policy.LocalePtBR},
		{"ja_JP.UTF-8", policy.LocaleEN},
		{"zh-Hans-CN", policy.LocaleEN},
		{"es-419", policy.LocaleEN},
	}
	for _, tc := range validLocales {
		got, err := policy.NormalizeLocale(tc.raw)
		if err != nil {
			t.Errorf("NormalizeLocale(%q) unexpected error: %v", tc.raw, err)
			continue
		}
		if got != tc.want {
			t.Errorf("NormalizeLocale(%q) = %q, want %q", tc.raw, got, tc.want)
		}
	}

	malformedLocales := []string{
		"../../etc/passwd",
		`..\..\windows\system32`,
		"en/US",
		`en\US`,
		".hidden",
		"@euro",
		"en..UTF-8",
		"en.",
		"en@",
		"en US",
		"123-456",
		"constructor",
	}
	for _, raw := range malformedLocales {
		if got, err := policy.NormalizeLocale(raw); err == nil {
			t.Errorf("NormalizeLocale(%q) expected error, got %q", raw, got)
		}
		if _, err := policy.LoadDefault(policy.Options{Locale: raw}); err == nil {
			t.Errorf("LoadDefault(Locale=%q) expected error, got nil", raw)
		}
	}
}

func TestImplicitOSLocaleFromEnv(t *testing.T) {
	t.Setenv("LC_ALL", "de_DE.UTF-8")
	t.Setenv("LC_MESSAGES", "fr_FR.UTF-8")
	t.Setenv("LANG", "en_US.UTF-8")

	resolved, err := policy.LoadDefault(policy.Options{})
	if err != nil {
		t.Fatalf("LoadDefault with LC_ALL=de_DE.UTF-8 failed: %v", err)
	}
	if resolved.Region.RegionCode != policy.RegionEU || resolved.Locale != policy.LocaleDE {
		t.Fatalf("got (%s, %s), want (EU, de)", resolved.Region.RegionCode, resolved.Locale)
	}
}

func TestStrictSchemaValidationNegativeFixtures(t *testing.T) {
	t.Parallel()
	t.Run("omitted redact_username", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		raw := string(memFS["defaults/privacy_redaction.json"].Data)
		mutated := strings.Replace(raw, `"redact_username": true,`, "", 1)
		if mutated == raw {
			t.Fatalf("failed to remove redact_username from fixture")
		}
		memFS["defaults/privacy_redaction.json"] = &fstest.MapFile{Data: []byte(mutated)}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "default", Locale: "en"}); err == nil {
			t.Fatalf("expected error for omitted problem_report.redact_username")
		}
	})

	t.Run("unknown nested field", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		raw := string(memFS["defaults/privacy_redaction.json"].Data)
		mutated := strings.Replace(raw, `"redact_username": true,`, `"redact_username": true, "unexpected_nested_flag": true,`, 1)
		memFS["defaults/privacy_redaction.json"] = &fstest.MapFile{Data: []byte(mutated)}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "default", Locale: "en"}); err == nil {
			t.Fatalf("expected error for unknown nested field")
		}
	})

	t.Run("wrong schema_version", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		raw := string(memFS["defaults/clinical.json"].Data)
		mutated := strings.Replace(raw, `"schema_version": 1`, `"schema_version": 2`, 1)
		memFS["defaults/clinical.json"] = &fstest.MapFile{Data: []byte(mutated)}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "default", Locale: "en"}); err == nil {
			t.Fatalf("expected error for wrong schema_version")
		}
	})

	t.Run("out-of-range floor min_samples", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		memFS["regions/EU.json"] = &fstest.MapFile{
			Data: []byte(`{
  "schema_version": 1,
  "kind": "region",
  "region_code": "EU",
  "clinical_lab_accreditation": "ISO 15189-accredited",
  "clinical_lab_example": "ISO 15189-accredited",
  "cohort_disclosure_floor": {"min_samples": 0}
}`),
		}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "EU", Locale: "de"}); err == nil {
			t.Fatalf("expected error for out-of-range cohort_disclosure_floor.min_samples=0")
		}
	})

	t.Run("out-of-range floor min_relatedness", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		memFS["regions/EU.json"] = &fstest.MapFile{
			Data: []byte(`{
  "schema_version": 1,
  "kind": "region",
  "region_code": "EU",
  "clinical_lab_accreditation": "ISO 15189-accredited",
  "clinical_lab_example": "ISO 15189-accredited",
  "cohort_disclosure_floor": {"min_relatedness": 1.5}
}`),
		}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "EU", Locale: "de"}); err == nil {
			t.Fatalf("expected error for out-of-range cohort_disclosure_floor.min_relatedness=1.5")
		}
	})

	t.Run("omitted required cohort_disclosure_floor key", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		memFS["regions/EU.json"] = &fstest.MapFile{
			Data: []byte(`{
  "schema_version": 1,
  "kind": "region",
  "region_code": "EU",
  "clinical_lab_accreditation": "ISO 15189-accredited",
  "clinical_lab_example": "ISO 15189-accredited"
}`),
		}
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "EU", Locale: "de"}); err == nil {
			t.Fatalf("expected error for omitted required cohort_disclosure_floor")
		}
	})

	t.Run("document identity mismatches", func(t *testing.T) {
		t.Parallel()
		memFS := cloneEmbeddedMapFS(t)
		memFS["regions/EU.json"] = memFS["regions/US.json"]
		if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "EU", Locale: "en"}); err == nil {
			t.Fatalf("expected error when regions/EU.json declares region_code US")
		}

		memFS2 := cloneEmbeddedMapFS(t)
		memFS2["locales/en.json"] = memFS2["locales/de.json"]
		if _, err := policy.LoadFromFS(memFS2, policy.Options{PolicyRegion: "default", Locale: "en"}); err == nil {
			t.Fatalf("expected error when locales/en.json declares locale de")
		}

		memFS3 := cloneEmbeddedMapFS(t)
		memFS3["locales/de.json"] = memFS3["locales/fr.json"]
		if _, err := policy.LoadFromFS(memFS3, policy.Options{PolicyRegion: "EU", Locale: "de"}); err == nil {
			t.Fatalf("expected error when locales/de.json declares locale fr")
		}
	})

	t.Run("missing non-disclaimer policy text reference", func(t *testing.T) {
		t.Parallel()
		for _, removedKey := range []string{
			"clinical.health_gate_body",
			"protection.lab_file_protected",
			"licenses.readiness_terms_notice",
			"clinical.lab_example_suffix",
		} {
			memFS := cloneEmbeddedMapFS(t)
			var doc struct {
				Schema        string            `json:"$schema,omitempty"`
				SchemaVersion int               `json:"schema_version"`
				Kind          string            `json:"kind"`
				Locale        string            `json:"locale"`
				Strings       map[string]string `json:"strings"`
			}
			if err := json.Unmarshal(memFS["locales/en.json"].Data, &doc); err != nil {
				t.Fatalf("unmarshal en.json: %v", err)
			}
			delete(doc.Strings, removedKey)
			encoded, err := json.Marshal(doc)
			if err != nil {
				t.Fatalf("marshal mutated en.json: %v", err)
			}
			memFS["locales/en.json"] = &fstest.MapFile{Data: encoded}
			if _, err := policy.LoadFromFS(memFS, policy.Options{PolicyRegion: "default", Locale: "en"}); err == nil {
				t.Fatalf("expected error when %q is missing from locales/en.json", removedKey)
			}
		}
	})
}

func TestLoadFromEmbeddedFSWithRegionalCohortFloor(t *testing.T) {
	t.Parallel()
	memFS := cloneEmbeddedMapFS(t)

	// Inject a sparse EU regional cohort floor (only min_samples + small fraction) into the in-memory FS.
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
	canonical, err := policy.CanonicalJSON(resolved)
	if err != nil {
		t.Fatalf("CanonicalJSON failed: %v", err)
	}
	if !strings.Contains(string(canonical), `"cohort_disclosure_floor":{"min_allele_count":15,"min_carriers":null,"min_relatedness":0.12,"min_samples":30}`) {
		t.Fatalf("expected normalized 4-key floor in canonical JSON, got: %s", string(canonical))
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
// WGSE_POLICY_PARITY_DUMP=1 is set. When WGSE_POLICY_DIR is set, loads from that directory.
func TestCrossLayerParityDump(t *testing.T) {
	t.Parallel()
	if os.Getenv("WGSE_POLICY_PARITY_DUMP") != "1" {
		return
	}
	customDir := os.Getenv("WGSE_POLICY_DIR")
	customPairs := os.Getenv("WGSE_POLICY_PAIRS")
	pairs := []struct {
		region string
		locale string
	}{
		{"default", "en"},
		{"US", "en"},
		{"EU", "de"},
		{"GB", "en"},
	}
	if customPairs != "" {
		pairs = nil
		for _, item := range strings.Split(customPairs, ",") {
			r, l, _ := strings.Cut(item, ":")
			pairs = append(pairs, struct {
				region string
				locale string
			}{r, l})
		}
	}
	snapshots := make([]paritySnapshot, 0, len(pairs))
	for _, pair := range pairs {
		opts := policy.Options{
			PolicyRegion: pair.region,
			Locale:       pair.locale,
		}
		var (
			resolved *policy.ResolvedPolicy
			err      error
		)
		if customDir != "" {
			resolved, err = policy.LoadFromDir(customDir, opts)
		} else {
			resolved, err = policy.LoadDefault(opts)
		}
		if err != nil {
			t.Fatalf("Load(%s, %s): %v", pair.region, pair.locale, err)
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
