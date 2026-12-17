package policy_test

import (
	"errors"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	cachedDefaultPolicyOnce sync.Once
	cachedDefaultPolicyVal  *policy.ResolvedPolicy
	cachedDefaultPolicyErr  error
)

func cachedDefaultPolicy(t *testing.T) *policy.ResolvedPolicy {
	t.Helper()
	cachedDefaultPolicyOnce.Do(func() {
		cachedDefaultPolicyVal, cachedDefaultPolicyErr = policy.ResolveFor("default", "en")
	})
	if cachedDefaultPolicyErr != nil {
		t.Fatalf("ResolveFor(default, en): %v", cachedDefaultPolicyErr)
	}
	return cachedDefaultPolicyVal
}

func TestToolLicenseHelpersAndGates(t *testing.T) {
	t.Parallel()
	resolved := cachedDefaultPolicy(t)

	// Dorado acceptance gate.
	dorado := resolved.DoradoLicense()
	if !dorado.RequiresAcceptance || dorado.ConsentVersion < 1 {
		t.Fatalf("unexpected Dorado license policy: %+v", dorado)
	}
	if err := resolved.RequireDoradoAcceptance(false); !errors.Is(err, policy.ErrLicenseAcceptanceRequired) {
		t.Fatalf("expected ErrLicenseAcceptanceRequired when unaccepted, got %v", err)
	}
	if err := resolved.RequireDoradoAcceptance(true); err != nil {
		t.Fatalf("expected nil error when Dorado license accepted, got %v", err)
	}
	if dorado.ConsentVersion != resolved.Clinical.ConsentVersions.DoradoLicense {
		t.Fatalf("dorado consent_version mismatch: licenses=%d clinical=%d", dorado.ConsentVersion, resolved.Clinical.ConsentVersions.DoradoLicense)
	}

	// Paraphase dual-licence engine and PL:PACBIO enforcement.
	para := resolved.ParaphaseLicense()
	if got := resolved.ParaphaseEngineLicense(false); got != para.BSDLicense || got != "BSD-3-Clause-Clear" {
		t.Fatalf("ParaphaseEngineLicense(false) = %q", got)
	}
	if got := resolved.ParaphaseEngineLicense(true); got != para.PacBioLicense || got != "PacBio Software License Agreement" {
		t.Fatalf("ParaphaseEngineLicense(true) = %q", got)
	}
	if err := resolved.ValidateParaphasePacBioPlatformTags([]string{"PACBIO", "pacbio"}); err != nil {
		t.Fatalf("valid PacBio tags rejected: %v", err)
	}
	if err := resolved.ValidateParaphasePacBioPlatformTags(nil); !errors.Is(err, policy.ErrParaphasePlatformTagRequired) {
		t.Fatalf("expected ErrParaphasePlatformTagRequired for empty tags, got %v", err)
	}
	if err := resolved.ValidateParaphasePacBioPlatformTags([]string{"PACBIO", "ONT"}); !errors.Is(err, policy.ErrParaphasePlatformTagRequired) {
		t.Fatalf("expected ErrParaphasePlatformTagRequired for mixed tags, got %v", err)
	}

	// Cyrius non-bundling constraint.
	cyrius := resolved.CyriusLicense()
	if resolved.CyriusBundleAllowed() {
		t.Fatalf("Cyrius bundling must remain forbidden")
	}
	if !cyrius.NoncommercialOnly || cyrius.PinnedVersion != "1.1.1" {
		t.Fatalf("unexpected Cyrius license policy: %+v", cyrius)
	}

	// gene.iobio consent alignment.
	iobio := resolved.GeneIobioLicense()
	if !iobio.NotForClinicalUse || iobio.ConsentVersion != resolved.Clinical.ConsentVersions.GeneIobio {
		t.Fatalf("unexpected gene.iobio license policy: %+v", iobio)
	}
	if iobio.ConsentVersion != resolved.NetworkLinks.ExternalTools.GeneIobioConsentVersion {
		t.Fatalf("gene.iobio consent_version mismatch between licenses and network_links")
	}

	// Readiness terms notice across locales.
	for _, locale := range []string{"en", "de", "fr", "pt-BR"} {
		notice, err := policy.ResolveReadinessTermsNotice(locale)
		if err != nil {
			t.Fatalf("ResolveReadinessTermsNotice(%s): %v", locale, err)
		}
		if strings.TrimSpace(notice) == "" {
			t.Fatalf("empty readiness terms notice for locale %s", locale)
		}
	}
}

func TestPGSCatalogCuratedScoresAndAuthorLicenseDetection(t *testing.T) {
	t.Parallel()
	resolved := cachedDefaultPolicy(t)

	bmi, ok := resolved.CuratedPGSScore("bmi")
	if !ok || bmi != "PGS005198" {
		t.Fatalf("expected curated bmi score PGS005198 (non-NC replacement for PGS000027), got (%q, %v)", bmi, ok)
	}
	if _, ok := resolved.CuratedPGSScore("nonexistent"); ok {
		t.Fatalf("unexpected curated score for nonexistent trait")
	}

	cases := []struct {
		text       string
		restricted bool
	}{
		{"", false},
		{"PGS obtained from the Catalog should be cited appropriately, and used in accordance with any licensing restrictions set by the authors.", false},
		{"Creative Commons Attribution 4.0 International (CC BY 4.0).", false},
		{"Creative Commons Attribution 4.0 (CC BY 4.0)", false},
		{"CC-BY-4.0", false},
		{"Freely available to the academic community for research use.", true},
		{"Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0).", true},
		{"Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)", true},
		{"CC BY 4.0. Commercial use needs the authors' permission.", true},
	}
	for _, tc := range cases {
		got, err := resolved.IsPGSAuthorLicense(tc.text)
		if err != nil {
			t.Fatalf("IsPGSAuthorLicense(%q): %v", tc.text, err)
		}
		if got != tc.restricted {
			t.Fatalf("IsPGSAuthorLicense(%q) = %v, want %v", tc.text, got, tc.restricted)
		}
	}
}

func TestResourceLicenseLookupAliasesAndLocalizedSummaries(t *testing.T) {
	t.Parallel()
	resolvedEN := cachedDefaultPolicy(t)

	// Alias resolution matches canonical entries.
	if policy.CanonicalResourceLicenseID("gene-map") != "gene_map" {
		t.Fatalf("expected gene-map -> gene_map")
	}
	if policy.CanonicalResourceLicenseID("microarray-targets") != "microarray" {
		t.Fatalf("expected microarray-targets -> microarray")
	}

	geneMap, err := resolvedEN.RequireResourceLicense("gene-map")
	if err != nil {
		t.Fatalf("RequireResourceLicense(gene-map): %v", err)
	}
	if !geneMap.Redistributable {
		t.Fatalf("expected gene_map redistributable=true")
	}

	redistrib, err := resolvedEN.ResourceRedistributable("cadd")
	if err != nil {
		t.Fatalf("ResourceRedistributable(cadd): %v", err)
	}
	if redistrib {
		t.Fatalf("expected cadd redistributable=false")
	}

	// Unknown ID fails closed with ErrUnknownResourceLicense.
	if _, err := resolvedEN.RequireResourceLicense("does-not-exist"); !errors.Is(err, policy.ErrUnknownResourceLicense) {
		t.Fatalf("expected ErrUnknownResourceLicense, got %v", err)
	}
	if _, err := resolvedEN.RequireResourceLicenseSummary("does-not-exist"); !errors.Is(err, policy.ErrUnknownResourceLicense) {
		t.Fatalf("expected ErrUnknownResourceLicense for summary, got %v", err)
	}

	// Owner-approved #5: ancestry summary preserves derived-component caveat across all 4 locales.
	localeChecks := map[string]struct {
		wantSnippet      string
		forbiddenSnippet string
	}{
		"en":    {"terms for all derived components unspecified", "free for any use"},
		"de":    {"abgeleiteten Komponenten nicht angegeben", "frei für jede Verwendung"},
		"fr":    {"composants dérivés", "libre pour tout usage"},
		"pt-BR": {"componentes derivados", "livre para qualquer uso"},
	}
	for locale, check := range localeChecks {
		summary, err := policy.ResolveResourceLicenseSummary("ancestry", locale)
		if err != nil {
			t.Fatalf("ResolveResourceLicenseSummary(ancestry, %s): %v", locale, err)
		}
		if !strings.Contains(summary, check.wantSnippet) {
			t.Fatalf("ancestry summary (%s) %q missing %q", locale, summary, check.wantSnippet)
		}
		if strings.Contains(summary, check.forbiddenSnippet) {
			t.Fatalf("ancestry summary (%s) %q contains drifted claim %q", locale, summary, check.forbiddenSnippet)
		}
	}

	// Every resource in licenses.json must resolve to a non-empty summary across all 4 locales.
	for _, locale := range []string{"en", "de", "fr", "pt-BR"} {
		resolved, err := policy.ResolveFor("default", locale)
		if err != nil {
			t.Fatalf("ResolveFor(%s): %v", locale, err)
		}
		for id, entry := range resolved.Licenses.ResourceLicenses {
			summary, err := resolved.RequireResourceLicenseSummary(id)
			if err != nil || strings.TrimSpace(summary) == "" {
				t.Fatalf("missing summary for %s in %s: %q (%v)", id, locale, summary, err)
			}
			if locale == "en" && summary != entry.Summary {
				t.Fatalf("en locale summary drifted from licenses.json for %s: %q vs %q", id, summary, entry.Summary)
			}
		}
	}
}

func TestUseTypePolicyEnforcement(t *testing.T) {
	t.Parallel()
	resolved := cachedDefaultPolicy(t)
	if resolved.DefaultUseType() != policy.UseTypePersonal {
		t.Fatalf("DefaultUseType() = %q, want personal", resolved.DefaultUseType())
	}
	if got, ok := resolved.ParseUseType("  Commercial "); !ok || got != policy.UseTypeCommercial {
		t.Fatalf("ParseUseType(Commercial) = (%q, %v)", got, ok)
	}
	if _, ok := resolved.ParseUseType("enterprise"); ok {
		t.Fatalf("expected invalid use_type to fail parsing")
	}

	// Restricted resources and tools reject commercial with summary & URL, allow personal/academic.
	for _, id := range []string{"cadd", "revel", "spliceai", "pharmgkb", "mitotree-rcrs", "ucsc-liftover-chains", "benchmark-ont-hg002", "gene_iobio", "dorado", "cyrius"} {
		if err := resolved.RequireAllowedUse(id, policy.UseTypePersonal); err != nil {
			t.Fatalf("RequireAllowedUse(%q, personal): %v", id, err)
		}
		if err := resolved.RequireAllowedUse(id, policy.UseTypeAcademic); err != nil {
			t.Fatalf("RequireAllowedUse(%q, academic): %v", id, err)
		}
		err := resolved.RequireAllowedUse(id, policy.UseTypeCommercial)
		if !errors.Is(err, policy.ErrUseTypeDisallowed) {
			t.Fatalf("RequireAllowedUse(%q, commercial) = %v, want ErrUseTypeDisallowed", id, err)
		}
		if !strings.Contains(err.Error(), "https://") {
			t.Fatalf("RequireAllowedUse(%q, commercial) missing terms URL: %v", id, err)
		}
	}

	// Unverified entries without verified commercial restriction:
	// IsUseAllowed returns false (never false-affirmative), UsePolicyDecision returns "unverified",
	// and RequireAllowedUse does NOT blanket-block them.
	for _, id := range []string{"gerp", "gerp-hg19", "gnomad", "gnomad-v2.1.1", "ancestry-ref", "bootstrap", "microarray-targets"} {
		allowed, err := resolved.IsUseAllowed(id, policy.UseTypeCommercial)
		if err != nil || allowed {
			t.Fatalf("IsUseAllowed(%q, commercial) = (%v, %v), want (false, nil)", id, allowed, err)
		}
		decision, err := resolved.UsePolicyDecision(id, policy.UseTypeCommercial)
		if err != nil || decision != policy.UseDecisionUnverified {
			t.Fatalf("UsePolicyDecision(%q, commercial) = (%q, %v), want unverified", id, decision, err)
		}
		if err := resolved.RequireAllowedUse(id, policy.UseTypeCommercial); err != nil {
			t.Fatalf("RequireAllowedUse(%q, commercial) unexpectedly blocked unverified entry: %v", id, err)
		}
	}

	// Unverified with verified upstream commercial restriction (clair3-models-rerio):
	// blocks commercial, keeps personal/academic unverified (not false-affirmative and not blocked).
	if err := resolved.RequireAllowedUse("clair3-models-rerio", policy.UseTypeCommercial); !errors.Is(err, policy.ErrUseTypeDisallowed) {
		t.Fatalf("RequireAllowedUse(clair3-models-rerio, commercial) = %v, want ErrUseTypeDisallowed", err)
	}
	if allowed, err := resolved.IsUseAllowed("clair3-models-rerio", policy.UseTypePersonal); err != nil || allowed {
		t.Fatalf("IsUseAllowed(clair3-models-rerio, personal) = (%v, %v), want (false, nil)", allowed, err)
	}
	if err := resolved.RequireAllowedUse("clair3-models-rerio", policy.UseTypePersonal); err != nil {
		t.Fatalf("RequireAllowedUse(clair3-models-rerio, personal) unexpectedly blocked: %v", err)
	}

	// Exact encoding: PGS000027 is academic-only.
	if err := resolved.RequireAllowedUse("PGS000027", policy.UseTypeAcademic); err != nil {
		t.Fatalf("RequireAllowedUse(PGS000027, academic): %v", err)
	}
	for _, ut := range []policy.UseType{policy.UseTypePersonal, policy.UseTypeCommercial} {
		if err := resolved.RequireAllowedUse("pgs-score:PGS000027", ut); !errors.Is(err, policy.ErrUseTypeDisallowed) {
			t.Fatalf("RequireAllowedUse(PGS000027, %q) = %v, want ErrUseTypeDisallowed", ut, err)
		}
	}

	// Verified unrestricted resources (including build/release-specific gerp-hg38 and gnomad-v4.1) are never blocked.
	for _, id := range []string{"clinvar", "alphamissense", "gnomad-v4.1", "gerp-hg38", "dbsnp", "gene-map", "phylop", "vep", "paraphase"} {
		if allowed, err := resolved.IsUseAllowed(id, policy.UseTypeCommercial); err != nil || !allowed {
			t.Fatalf("IsUseAllowed(%q, commercial) = (%v, %v), want (true, nil)", id, allowed, err)
		}
		if err := resolved.RequireAllowedUse(id, policy.UseTypeCommercial); err != nil {
			t.Fatalf("RequireAllowedUse(%q, commercial) unexpectedly blocked: %v", id, err)
		}
	}

	// Unknown ID and invalid use_type fail closed.
	if err := resolved.RequireAllowedUse("no-such-resource", policy.UseTypeCommercial); !errors.Is(err, policy.ErrUnknownResourceLicense) {
		t.Fatalf("expected ErrUnknownResourceLicense, got %v", err)
	}
	if err := resolved.RequireAllowedUse("cadd", policy.UseType("enterprise")); !errors.Is(err, policy.ErrInvalidUseType) {
		t.Fatalf("expected ErrInvalidUseType, got %v", err)
	}
}
