package policy_test

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func intPtr(v int) *int             { return &v }
func float64Ptr(v float64) *float64 { return &v }

func TestDestructiveAndLabOriginalProtection(t *testing.T) {
	resolved, err := policy.ResolveFor("default", "en")
	if err != nil {
		t.Fatalf("ResolveFor(default, en): %v", err)
	}

	dest := resolved.DestructivePolicy()
	if dest.DefaultAllowDestructive || dest.DefaultAllowReferenceRemoval || dest.DefaultAllowRemovals {
		t.Fatalf("destructive defaults must all be false: %+v", dest)
	}
	if !resolved.ForbidDestructiveOneClickRerun() {
		t.Fatalf("destructive one-click rerun must remain forbidden")
	}
	if resolved.DestructiveDisabledCode() != "destructive" {
		t.Fatalf("DestructiveDisabledCode() = %q", resolved.DestructiveDisabledCode())
	}
	if resolved.LabFileProtectedCode() != "lab_file_protected" {
		t.Fatalf("LabFileProtectedCode() = %q", resolved.LabFileProtectedCode())
	}
	if resolved.ConversionRequiredCode() != "conversion_required" {
		t.Fatalf("ConversionRequiredCode() = %q", resolved.ConversionRequiredCode())
	}
	if resolved.ConversionRequiredStatus() != "equivalent" {
		t.Fatalf("ConversionRequiredStatus() = %q", resolved.ConversionRequiredStatus())
	}

	// Origin deletability: only "generated" is deletable; lab/original/empty are protected.
	if !resolved.IsDeletableOrigin("generated") {
		t.Fatalf("generated origin must be deletable")
	}
	for _, protectedOrigin := range []string{"lab", "original", "", "unknown"} {
		if resolved.IsDeletableOrigin(protectedOrigin) {
			t.Fatalf("origin %q must not be deletable", protectedOrigin)
		}
		if err := resolved.RequireDeletableOrigin(protectedOrigin); !errors.Is(err, policy.ErrLabFileProtected) {
			t.Fatalf("RequireDeletableOrigin(%q) = %v, want ErrLabFileProtected", protectedOrigin, err)
		}
	}
	if err := resolved.RequireDeletableOrigin("generated"); err != nil {
		t.Fatalf("RequireDeletableOrigin(generated) = %v", err)
	}

	// Zero-valued and nil policies must fail closed even for empty origin.
	var nilPolicy *policy.ResolvedPolicy
	emptyPolicy := &policy.ResolvedPolicy{}
	for _, tc := range []struct {
		name string
		pol  *policy.ResolvedPolicy
	}{
		{name: "nil", pol: nilPolicy},
		{name: "zero-valued", pol: emptyPolicy},
	} {
		for _, origin := range []string{"", "generated", "lab"} {
			if tc.pol.IsDeletableOrigin(origin) {
				t.Fatalf("%s policy IsDeletableOrigin(%q) = true, want false", tc.name, origin)
			}
			if err := tc.pol.RequireDeletableOrigin(origin); !errors.Is(err, policy.ErrLabFileProtected) {
				t.Fatalf("%s policy RequireDeletableOrigin(%q) = %v, want ErrLabFileProtected", tc.name, origin, err)
			}
		}
	}

	if err := resolved.RequireDestructiveAllowed(false); !errors.Is(err, policy.ErrDestructiveDisabled) {
		t.Fatalf("RequireDestructiveAllowed(false) = %v, want ErrDestructiveDisabled", err)
	}
	if err := resolved.RequireDestructiveAllowed(true); err != nil {
		t.Fatalf("RequireDestructiveAllowed(true) = %v", err)
	}

	// Conversion verification guard.
	if err := resolved.RequireConversionVerification(false, "equivalent", true); !errors.Is(err, policy.ErrConversionRequired) {
		t.Fatalf("unconfirmed removal must fail with ErrConversionRequired, got %v", err)
	}
	if err := resolved.RequireConversionVerification(true, "mismatch", true); !errors.Is(err, policy.ErrConversionRequired) {
		t.Fatalf("non-equivalent status must fail with ErrConversionRequired, got %v", err)
	}
	if err := resolved.RequireConversionVerification(true, "equivalent", false); !errors.Is(err, policy.ErrConversionRequired) {
		t.Fatalf("non-removable verification must fail with ErrConversionRequired, got %v", err)
	}
	if err := resolved.RequireConversionVerification(true, "equivalent", true); err != nil {
		t.Fatalf("valid conversion verification rejected: %v", err)
	}

	// Online-only and filesystem protection defaults.
	if resolved.OnlineOnlyRefusalCode() != "file_online_only" {
		t.Fatalf("OnlineOnlyRefusalCode() = %q", resolved.OnlineOnlyRefusalCode())
	}
	if resolved.ReferenceUnconfirmedCode() != "reference_unconfirmed" {
		t.Fatalf("ReferenceUnconfirmedCode() = %q", resolved.ReferenceUnconfirmedCode())
	}
	if resolved.OnlineOnlyRefusalHTTPStatus() != 409 {
		t.Fatalf("OnlineOnlyRefusalHTTPStatus() = %d", resolved.OnlineOnlyRefusalHTTPStatus())
	}
	if !resolved.IsOnlineOnlyRefusalCode("file_online_only") || !resolved.IsOnlineOnlyRefusalCode("reference_unconfirmed") {
		t.Fatalf("expected online-only refusal codes to match")
	}
	if resolved.IsOnlineOnlyRefusalCode("other_error") || resolved.IsOnlineOnlyRefusalCode("") {
		t.Fatalf("unexpected match for non-online-only refusal code")
	}
	if !resolved.RefuseUNCNetworkPaths() || !resolved.RefuseSymlinkEscape() {
		t.Fatalf("filesystem protection must refuse UNC paths and symlink escapes")
	}

	// Localized lab-original protection text across all 4 locales.
	for _, locale := range []string{"en", "de", "fr", "pt-BR"} {
		text, err := policy.ResolveLabFileProtectedText(locale)
		if err != nil {
			t.Fatalf("ResolveLabFileProtectedText(%s): %v", locale, err)
		}
		if strings.TrimSpace(text) == "" {
			t.Fatalf("empty lab_file_protected text for locale %s", locale)
		}
	}
}

func TestYDnaSexGateAsymmetryOwnerApproved7(t *testing.T) {
	resolved := policy.Default()
	gate := resolved.YDnaSexGatePolicy()

	if gate.BlockCode != "no_y_chromosome" ||
		gate.ForcedWarningCode != "y_sex_forced" ||
		gate.UnknownWarningCode != "y_sex_unknown" ||
		gate.ExtractFemaleWarningCode != "sample_female" ||
		gate.ExtractSkippedWarningCode != "sex_check_skipped" {
		t.Fatalf("unexpected Y-DNA sex-gate codes: %+v", gate)
	}

	// Block-unless-forced commands & operations.
	for _, cmd := range []string{"lineage y", "lineage y-str", "lineage y-private"} {
		if !resolved.IsYLineageCommand(cmd) {
			t.Fatalf("expected IsYLineageCommand(%q) = true", cmd)
		}
		if mode := resolved.YDnaGateModeForCommand(cmd, ""); mode != policy.YDnaSexGateModeBlockUnlessForced {
			t.Fatalf("YDnaGateModeForCommand(%q) = %q, want block_unless_forced", cmd, mode)
		}
	}
	for _, op := range []string{"lineage/y", "lineage/y-str", "lineage/y-private"} {
		if !resolved.IsYLineageOperation(op) {
			t.Fatalf("expected IsYLineageOperation(%q) = true", op)
		}
	}

	// Warn-only extraction targets (y / ymt) vs unrelated targets (mt / autosomes).
	for _, target := range []string{"y", "ymt", "Y", "YMT", ""} {
		if mode := resolved.YDnaGateModeForCommand("extract", target); mode != policy.YDnaSexGateModeWarnOnly {
			t.Fatalf("YDnaGateModeForCommand(extract, %q) = %q, want warn_only", target, mode)
		}
	}
	if mode := resolved.YDnaGateModeForCommand("extract", "mt"); mode != policy.YDnaSexGateModeNone {
		t.Fatalf("YDnaGateModeForCommand(extract, mt) = %q, want none", mode)
	}
	if resolved.IsYLineageCommand("lineage mt") || resolved.IsYLineageOperation("lineage/mt") {
		t.Fatalf("mtDNA must not be classified as Y-DNA lineage")
	}

	// Blocking confidence checks.
	if !resolved.IsYSexBlockingConfidence("high", false) || !resolved.IsYSexBlockingConfidence("medium", false) {
		t.Fatalf("high and medium confidences must block")
	}
	if !resolved.IsYSexBlockingConfidence("low", true) {
		t.Fatalf("declared sex must block even when confidence is low")
	}
	if resolved.IsYSexBlockingConfidence("low", false) || resolved.IsYSexBlockingConfidence("", false) {
		t.Fatalf("low/empty undeclared confidence must not block")
	}
}

func TestCohortDisclosureDefaultsAndRegionalFloorOwnerApproved8(t *testing.T) {
	resolved := policy.Default()
	cd := resolved.CohortDisclosurePolicy()
	if cd.MinSamples != 21 || cd.MinAlleleCount != 10 || cd.MinCarriers != 10 || cd.MinRelatedness != 0.09 {
		t.Fatalf("unexpected default cohort disclosure minimums: %+v", cd)
	}
	if !cd.BeaconRefuseBelowMinimums {
		t.Fatalf("BeaconRefuseBelowMinimums must default to true")
	}
	if resolved.CohortDisclosureFloor() != nil {
		t.Fatalf("default shipped region must have nil cohort_disclosure_floor")
	}

	// Without a regional floor, explicit user/config overrides are honored.
	custom := resolved.EffectiveCohortMinimums(policy.CohortMinimumsRequest{
		MinSamples:     intPtr(4),
		MinAlleleCount: intPtr(2),
		MinCarriers:    intPtr(2),
		MinRelatedness: float64Ptr(0.05),
	})
	if custom.MinSamples != 4 || custom.MinAlleleCount != 2 || custom.MinCarriers != 2 || custom.MinRelatedness != 0.05 {
		t.Fatalf("unexpected custom minimums without floor: %+v", custom)
	}

	// Beacon refusal below minimum.
	if err := resolved.BeaconAllowsRelease(20, policy.CohortMinimumsRequest{}); !errors.Is(err, policy.ErrBeaconBelowMinimums) {
		t.Fatalf("expected ErrBeaconBelowMinimums for 20 < 21, got %v", err)
	}
	if err := resolved.BeaconAllowsRelease(21, policy.CohortMinimumsRequest{}); err != nil {
		t.Fatalf("expected nil for 21 >= 21, got %v", err)
	}

	// Localized Beacon warning across all 4 locales.
	for _, locale := range []string{"en", "de", "fr", "pt-BR"} {
		warning, err := policy.ResolveBeaconSensitiveWarning(locale)
		if err != nil {
			t.Fatalf("ResolveBeaconSensitiveWarning(%s): %v", locale, err)
		}
		if strings.TrimSpace(warning) == "" {
			t.Fatalf("empty beacon warning for locale %s", locale)
		}
	}

	// Custom regional overlay with stricter cohort_disclosure_floor clamps defaults AND user overrides.
	tmpRoot := t.TempDir()
	copyEmbeddedPolicyToDir(t, tmpRoot)
	euFloor := `{
  "$schema": "../schemas/policy.1.schema.json",
  "schema_version": 1,
  "kind": "region",
  "region_code": "EU",
  "clinical_lab_accreditation": "ISO 15189-accredited",
  "clinical_lab_example": "ISO 15189-accredited",
  "cohort_disclosure_floor": {
    "min_samples": 30,
    "min_allele_count": 15,
    "min_carriers": 12,
    "min_relatedness": 0.12
  }
}
`
	if err := os.WriteFile(filepath.Join(tmpRoot, "regions", "EU.json"), []byte(euFloor), 0o644); err != nil {
		t.Fatalf("write EU.json: %v", err)
	}
	euResolved, err := policy.LoadFromFS(os.DirFS(tmpRoot), policy.Options{
		OSLocale:     "de-DE",
		PolicyRegion: "EU",
		Locale:       "en",
	})
	if err != nil {
		t.Fatalf("LoadFromFS(EU): %v", err)
	}
	if euResolved.CohortDisclosurePolicy().MinSamples != 30 {
		t.Fatalf("expected EU regional default min_samples=30, got %d", euResolved.CohortDisclosurePolicy().MinSamples)
	}
	// Attempting to lower below regional floor is clamped up to the floor.
	clamped := euResolved.EffectiveCohortMinimums(policy.CohortMinimumsRequest{
		MinSamples:     intPtr(5),
		MinAlleleCount: intPtr(3),
		MinCarriers:    intPtr(4),
		MinRelatedness: float64Ptr(0.05),
	})
	if clamped.MinSamples != 30 || clamped.MinAlleleCount != 15 || clamped.MinCarriers != 12 || clamped.MinRelatedness != 0.12 {
		t.Fatalf("expected EU regional floor clamping, got %+v", clamped)
	}
	// Requesting above the floor is preserved.
	higher := euResolved.EffectiveCohortMinimums(policy.CohortMinimumsRequest{
		MinSamples: intPtr(50),
	})
	if higher.MinSamples != 50 {
		t.Fatalf("expected higher override 50 to be preserved, got %d", higher.MinSamples)
	}
	// Beacon refuses 25 samples under EU floor of 30 even if caller passed MinSamples=10.
	if err := euResolved.BeaconAllowsRelease(25, policy.CohortMinimumsRequest{MinSamples: intPtr(10)}); !errors.Is(err, policy.ErrBeaconBelowMinimums) {
		t.Fatalf("expected EU floor to block Beacon release of 25 samples, got %v", err)
	}
}

func TestProtectionNilReceiverSafety(t *testing.T) {
	var nilPolicy *policy.ResolvedPolicy
	if nilPolicy.IsDeletableOrigin("generated") {
		t.Fatalf("nil receiver must fail closed on IsDeletableOrigin")
	}
	if err := nilPolicy.RequireDeletableOrigin("generated"); !errors.Is(err, policy.ErrLabFileProtected) {
		t.Fatalf("nil receiver RequireDeletableOrigin = %v", err)
	}
	if err := nilPolicy.RequireDestructiveAllowed(true); !errors.Is(err, policy.ErrDestructiveDisabled) {
		t.Fatalf("nil receiver RequireDestructiveAllowed = %v", err)
	}
	if err := nilPolicy.RequireConversionVerification(true, "equivalent", true); !errors.Is(err, policy.ErrConversionRequired) {
		t.Fatalf("nil receiver RequireConversionVerification = %v", err)
	}
	if !nilPolicy.ForbidDestructiveOneClickRerun() || !nilPolicy.RefuseUNCNetworkPaths() || !nilPolicy.RefuseSymlinkEscape() {
		t.Fatalf("nil receiver must fail closed on safety booleans")
	}
	if nilPolicy.YDnaGateModeForCommand("lineage y", "") != policy.YDnaSexGateModeNone {
		t.Fatalf("nil receiver YDnaGateModeForCommand must return none")
	}
	if err := nilPolicy.BeaconAllowsRelease(100, policy.CohortMinimumsRequest{}); !errors.Is(err, policy.ErrBeaconBelowMinimums) {
		t.Fatalf("nil receiver BeaconAllowsRelease = %v", err)
	}
}

func copyEmbeddedPolicyToDir(t *testing.T, dest string) {
	t.Helper()
	srcRoot := filepath.Join("embedded")
	err := filepath.WalkDir(srcRoot, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(srcRoot, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dest, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(target, data, 0o644)
	})
	if err != nil {
		t.Fatalf("copy embedded policy: %v", err)
	}
}
