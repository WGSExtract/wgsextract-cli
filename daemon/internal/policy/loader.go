package policy

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"os"
	"regexp"
	"strings"
	"sync"
)

var (
	// SupportedRegions lists every supported regional overlay code.
	SupportedRegions = []RegionCode{RegionDefault, RegionUS, RegionEU, RegionGB}
	// SupportedLocales lists every supported policy locale code.
	SupportedLocales = []LocaleCode{LocaleEN, LocaleDE, LocaleFR, LocalePtBR}

	euCountryCodes = map[string]struct{}{
		"AT": {}, "BE": {}, "BG": {}, "CY": {}, "CZ": {}, "DE": {}, "DK": {},
		"EE": {}, "ES": {}, "FI": {}, "FR": {}, "GR": {}, "HR": {}, "HU": {},
		"IE": {}, "IT": {}, "LT": {}, "LU": {}, "LV": {}, "MT": {}, "NL": {},
		"PL": {}, "PT": {}, "RO": {}, "SE": {}, "SI": {}, "SK": {},
	}

	localeExact = map[string]LocaleCode{
		"en":    LocaleEN,
		"de":    LocaleDE,
		"fr":    LocaleFR,
		"pt-br": LocalePtBR,
	}

	localePrimary = map[string]LocaleCode{
		"en": LocaleEN,
		"de": LocaleDE,
		"fr": LocaleFR,
		"pt": LocalePtBR,
	}

	// validLocaleTagRe validates well-formed BCP-47 / POSIX locale tags before
	// stripping encoding (.) or modifier (@) suffixes so path syntax such as
	// "../../etc/passwd" is always rejected fail-closed.
	validLocaleTagRe = regexp.MustCompile(
		`^(?:[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*|[Cc]|[Pp][Oo][Ss][Ii][Xx])(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)?(?:@[A-Za-z0-9][A-Za-z0-9_-]*)?$`,
	)
)

func validateLocaleTag(tag string) (string, error) {
	trimmed := strings.TrimSpace(tag)
	if trimmed == "" {
		return "", nil
	}
	if strings.ContainsAny(trimmed, "/\\\x00") || strings.Contains(trimmed, "..") || !validLocaleTagRe.MatchString(trimmed) {
		return "", fmt.Errorf("malformed locale tag %q", tag)
	}
	return trimmed, nil
}

// SystemLocaleTag reads the local POSIX locale tag strictly offline (never GeoIP).
// Unrecognized or non-BCP-47 implicit host values degrade to "" (default/en).
func SystemLocaleTag() string {
	for _, key := range []string{"LC_ALL", "LC_MESSAGES", "LANG"} {
		if value := strings.TrimSpace(os.Getenv(key)); value != "" {
			if valid, err := validateLocaleTag(value); err == nil {
				return valid
			}
			return ""
		}
	}
	return ""
}

func stripLocaleModifiers(validTag string) string {
	clean := validTag
	if idx := strings.IndexByte(clean, '@'); idx >= 0 {
		clean = clean[:idx]
	}
	if idx := strings.IndexByte(clean, '.'); idx >= 0 {
		clean = clean[:idx]
	}
	clean = strings.ReplaceAll(clean, "_", "-")
	return strings.Trim(clean, "-")
}

func isASCIIAlpha(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')) {
			return false
		}
	}
	return true
}

func extractRegionSubtag(validTag string) string {
	clean := stripLocaleModifiers(validTag)
	upper := strings.ToUpper(clean)
	if clean == "" || upper == "C" || upper == "POSIX" {
		return ""
	}
	rawParts := strings.Split(clean, "-")
	parts := make([]string, 0, len(rawParts))
	for _, part := range rawParts {
		if part != "" {
			parts = append(parts, part)
		}
	}
	if len(parts) < 2 {
		return ""
	}
	idx := 1
	if len(parts[idx]) == 4 && isASCIIAlpha(parts[idx]) {
		idx++
	}
	if idx < len(parts) && len(parts[idx]) == 2 && isASCIIAlpha(parts[idx]) {
		return strings.ToUpper(parts[idx])
	}
	return ""
}

func mapCountryToRegion(countryCode string) RegionCode {
	code := strings.ToUpper(strings.TrimSpace(countryCode))
	switch code {
	case "US":
		return RegionUS
	case "GB", "UK":
		return RegionGB
	case "EU":
		return RegionEU
	}
	if _, ok := euCountryCodes[code]; ok {
		return RegionEU
	}
	return RegionDefault
}

// DetectRegion resolves the policy region strictly offline from an explicit override or OS locale tag.
// It never uses network requests or GeoIP, and rejects malformed locale tags or unsupported overrides.
func DetectRegion(localeTag, policyRegionOverride string) (RegionCode, error) {
	validLocale, err := validateLocaleTag(localeTag)
	if err != nil {
		return "", err
	}
	if trimmed := strings.TrimSpace(policyRegionOverride); trimmed != "" {
		upper := strings.ToUpper(trimmed)
		switch upper {
		case "DEFAULT":
			return RegionDefault, nil
		case "US":
			return RegionUS, nil
		case "GB", "UK":
			return RegionGB, nil
		case "EU":
			return RegionEU, nil
		}
		if _, ok := euCountryCodes[upper]; ok {
			return RegionEU, nil
		}
		return "", fmt.Errorf("unsupported policy_region override %q", trimmed)
	}
	country := extractRegionSubtag(validLocale)
	if country == "" {
		return RegionDefault, nil
	}
	return mapCountryToRegion(country), nil
}

// NormalizeLocale validates and maps a well-formed BCP-47 / POSIX locale tag to a
// supported policy locale (falling back to English for well-formed unsupported tags).
// Malformed tags and path syntax are rejected fail-closed.
func NormalizeLocale(localeTag string) (LocaleCode, error) {
	validLocale, err := validateLocaleTag(localeTag)
	if err != nil {
		return "", err
	}
	clean := strings.ToLower(stripLocaleModifiers(validLocale))
	if clean == "" || clean == "c" || clean == "posix" {
		return LocaleEN, nil
	}
	if exact, ok := localeExact[clean]; ok {
		return exact, nil
	}
	primary, _, _ := strings.Cut(clean, "-")
	if mapped, ok := localePrimary[primary]; ok {
		return mapped, nil
	}
	return LocaleEN, nil
}

func normalizeCanonicalZero(v float64) float64 {
	if v == 0 {
		return 0
	}
	return v
}

func decodeStrictJSON[T any](fsys fs.FS, relPath, expectedKind string, dst *T, header *documentHeader) error {
	data, err := fs.ReadFile(fsys, relPath)
	if err != nil {
		return fmt.Errorf("read %s: %w", relPath, err)
	}
	if err := validateDocumentAgainstBundledSchema(data, relPath, expectedKind); err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(dst); err != nil {
		return fmt.Errorf("decode %s: %w", relPath, err)
	}
	if err := dec.Decode(&struct{}{}); err != io.EOF {
		return fmt.Errorf("decode %s: unexpected trailing tokens", relPath)
	}
	if header.SchemaVersion != 1 {
		return fmt.Errorf("%s: unsupported schema_version %d", relPath, header.SchemaVersion)
	}
	if header.Kind != expectedKind {
		return fmt.Errorf("%s: expected kind %q, got %q", relPath, expectedKind, header.Kind)
	}
	return nil
}

func applyRegionFloor(protection ProtectionPolicy, region RegionOverlay) ProtectionPolicy {
	floor := region.CohortDisclosureFloor
	if floor == nil {
		return protection
	}
	cd := protection.CohortDisclosure
	if floor.MinAlleleCount != nil && *floor.MinAlleleCount > cd.MinAlleleCount {
		cd.MinAlleleCount = *floor.MinAlleleCount
	}
	if floor.MinCarriers != nil && *floor.MinCarriers > cd.MinCarriers {
		cd.MinCarriers = *floor.MinCarriers
	}
	if floor.MinRelatedness != nil && *floor.MinRelatedness > cd.MinRelatedness {
		cd.MinRelatedness = normalizeCanonicalZero(*floor.MinRelatedness)
	}
	if floor.MinSamples != nil && *floor.MinSamples > cd.MinSamples {
		cd.MinSamples = *floor.MinSamples
	}
	protection.CohortDisclosure = cd
	return protection
}

func normalizePolicyFloats(p *ResolvedPolicy) {
	p.Protection.CohortDisclosure.MinRelatedness = normalizeCanonicalZero(p.Protection.CohortDisclosure.MinRelatedness)
	if p.Region.CohortDisclosureFloor != nil && p.Region.CohortDisclosureFloor.MinRelatedness != nil {
		v := normalizeCanonicalZero(*p.Region.CohortDisclosureFloor.MinRelatedness)
		p.Region.CohortDisclosureFloor.MinRelatedness = &v
	}
	p.Limits.HTTP.HeaderTimeoutMinSeconds = normalizeCanonicalZero(p.Limits.HTTP.HeaderTimeoutMinSeconds)
	p.Limits.QualityThresholds.AncestryMinShownFraction = normalizeCanonicalZero(p.Limits.QualityThresholds.AncestryMinShownFraction)
	p.Limits.QualityThresholds.PgsMinMatch = normalizeCanonicalZero(p.Limits.QualityThresholds.PgsMinMatch)
	p.Limits.QualityThresholds.QcMaxContamination = normalizeCanonicalZero(p.Limits.QualityThresholds.QcMaxContamination)
}

// CanonicalJSON serializes a resolved policy (excluding Digest) to RFC 8785 / JCS
// canonical compact UTF-8 JSON (sorted keys, no HTML escaping, ECMAScript float formatting).
func CanonicalJSON(p *ResolvedPolicy) ([]byte, error) {
	copyVal := *p
	normalizePolicyFloats(&copyVal)
	payload := canonicalPolicyPayload{
		Clinical:            copyVal.Clinical,
		Limits:              copyVal.Limits,
		Licenses:            copyVal.Licenses,
		Locale:              copyVal.Locale,
		NetworkLinks:        copyVal.NetworkLinks,
		PrivacyRedaction:    copyVal.PrivacyRedaction,
		Protection:          copyVal.Protection,
		Region:              copyVal.Region,
		ResolvedDisclaimers: copyVal.ResolvedDisclaimers,
		ResolvedTexts:       copyVal.ResolvedTexts,
		SchemaVersion:       copyVal.SchemaVersion,
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(payload); err != nil {
		return nil, fmt.Errorf("marshal canonical policy JSON: %w", err)
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
}

// ComputeDigest returns the canonical lowercase hex SHA-256 digest of a resolved policy.
func ComputeDigest(p *ResolvedPolicy) (string, error) {
	raw, err := CanonicalJSON(p)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:]), nil
}

// LoadFromDir loads and resolves policy files from an explicit filesystem directory.
func LoadFromDir(dir string, opts Options) (*ResolvedPolicy, error) {
	return LoadFromFS(os.DirFS(dir), opts)
}

// LoadDefault resolves the canonical embedded release policy assets with opts.
// It never searches or trusts the working directory.
func LoadDefault(opts Options) (*ResolvedPolicy, error) {
	return LoadFromFS(EmbeddedFS(), opts)
}

var (
	defaultPolicyOnce     sync.Once
	defaultPolicySnapshot *ResolvedPolicy
)

// Default returns the cached canonical default policy snapshot (region="default", locale="en")
// resolved via LoadDefault from the embedded release policy bundle.
func Default() *ResolvedPolicy {
	defaultPolicyOnce.Do(func() {
		resolved, err := LoadDefault(Options{
			OSLocale:     "en",
			PolicyRegion: string(RegionDefault),
			Locale:       string(LocaleEN),
		})
		if err != nil {
			panic(fmt.Sprintf("load canonical default policy: %v", err))
		}
		defaultPolicySnapshot = resolved
	})
	return defaultPolicySnapshot
}

type requiredTextRef struct {
	owner string
	key   string
}

func validateAllTextReferences(
	clinical ClinicalPolicy,
	licenses LicensesPolicy,
	networkLinks NetworkLinksPolicy,
	privacyRedaction PrivacyRedactionPolicy,
	protection ProtectionPolicy,
	resolvedTexts map[string]string,
) error {
	refs := []requiredTextRef{
		{"clinical.health_gate.acknowledge_text_key", clinical.HealthGate.AcknowledgeTextKey},
		{"clinical.health_gate.body_text_key", clinical.HealthGate.BodyTextKey},
		{"clinical.health_gate.once_text_key", clinical.HealthGate.OnceTextKey},
		{"clinical.health_gate.title_text_key", clinical.HealthGate.TitleTextKey},
		{"clinical.lab_example_suffix", "clinical.lab_example_suffix"},
		{"licenses.readiness_terms_notice_key", licenses.ReadinessTermsNoticeKey},
		{"network_links.external_tools.hirisplex_disclosure_key", networkLinks.ExternalTools.HirisplexDisclosureKey},
		{"privacy_redaction.remote_session.suppressed_text_key", privacyRedaction.RemoteSession.SuppressedTextKey},
		{"protection.cohort_disclosure.beacon_warning_key", protection.CohortDisclosure.BeaconWarningKey},
		{"protection.destructive.lab_file_protected_text_key", protection.Destructive.LabFileProtectedTextKey},
	}
	for _, ref := range refs {
		if _, ok := resolvedTexts[ref.key]; !ok {
			return fmt.Errorf("%s references missing locale key %q", ref.owner, ref.key)
		}
	}
	return nil
}

// LoadFromFS loads and resolves policy files from any fs.FS (os.DirFS or embed.FS)
// using the deterministic defaults -> regions -> locales cascade.
func LoadFromFS(fsys fs.FS, opts Options) (*ResolvedPolicy, error) {
	effectiveOSLocale := opts.OSLocale
	if effectiveOSLocale == "" {
		effectiveOSLocale = SystemLocaleTag()
	}
	regionCode, err := DetectRegion(effectiveOSLocale, opts.PolicyRegion)
	if err != nil {
		return nil, err
	}
	localeSource := opts.Locale
	if localeSource == "" {
		localeSource = effectiveOSLocale
	}
	localeCode, err := NormalizeLocale(localeSource)
	if err != nil {
		return nil, err
	}

	var clinicalDoc clinicalDocument
	if err := decodeStrictJSON(fsys, "defaults/clinical.json", "clinical", &clinicalDoc, &clinicalDoc.documentHeader); err != nil {
		return nil, err
	}
	var licensesDoc licensesDocument
	if err := decodeStrictJSON(fsys, "defaults/licenses.json", "licenses", &licensesDoc, &licensesDoc.documentHeader); err != nil {
		return nil, err
	}
	if err := validateResourceLicenseEntries(licensesDoc.ResourceLicenses); err != nil {
		return nil, err
	}
	var networkDoc networkLinksDocument
	if err := decodeStrictJSON(fsys, "defaults/network_links.json", "network_links", &networkDoc, &networkDoc.documentHeader); err != nil {
		return nil, err
	}
	var protectionDoc protectionDocument
	if err := decodeStrictJSON(fsys, "defaults/protection.json", "protection", &protectionDoc, &protectionDoc.documentHeader); err != nil {
		return nil, err
	}
	var privacyDoc privacyRedactionDocument
	if err := decodeStrictJSON(fsys, "defaults/privacy_redaction.json", "privacy_redaction", &privacyDoc, &privacyDoc.documentHeader); err != nil {
		return nil, err
	}
	var limitsDoc limitsDocument
	if err := decodeStrictJSON(fsys, "defaults/limits.json", "limits", &limitsDoc, &limitsDoc.documentHeader); err != nil {
		return nil, err
	}

	var regionDoc regionDocument
	regionPath := fmt.Sprintf("regions/%s.json", regionCode)
	if err := decodeStrictJSON(fsys, regionPath, "region", &regionDoc, &regionDoc.documentHeader); err != nil {
		return nil, err
	}
	if regionDoc.RegionCode != regionCode {
		return nil, fmt.Errorf("%s: region_code %q does not match %q", regionPath, regionDoc.RegionCode, regionCode)
	}
	protection := applyRegionFloor(protectionDoc.ProtectionPolicy, regionDoc.RegionOverlay)

	var baseLocaleDoc localeDocument
	if err := decodeStrictJSON(fsys, "locales/en.json", "locale", &baseLocaleDoc, &baseLocaleDoc.documentHeader); err != nil {
		return nil, err
	}
	if baseLocaleDoc.Locale != LocaleEN {
		return nil, fmt.Errorf("locales/en.json: locale %q does not match %q", baseLocaleDoc.Locale, LocaleEN)
	}
	mergedStrings := make(map[string]string, len(baseLocaleDoc.Strings))
	for k, v := range baseLocaleDoc.Strings {
		mergedStrings[k] = v
	}
	if localeCode != LocaleEN {
		var targetLocaleDoc localeDocument
		localePath := fmt.Sprintf("locales/%s.json", localeCode)
		if err := decodeStrictJSON(fsys, localePath, "locale", &targetLocaleDoc, &targetLocaleDoc.documentHeader); err != nil {
			return nil, err
		}
		if targetLocaleDoc.Locale != localeCode {
			return nil, fmt.Errorf("%s: locale %q does not match %q", localePath, targetLocaleDoc.Locale, localeCode)
		}
		for k, v := range targetLocaleDoc.Strings {
			mergedStrings[k] = v
		}
	}

	suffixTemplate, hasSuffix := mergedStrings["clinical.lab_example_suffix"]
	if !hasSuffix {
		return nil, fmt.Errorf("clinical.lab_example_suffix references missing locale key %q", "clinical.lab_example_suffix")
	}
	clinicalLabSuffix := ""
	if regionDoc.ClinicalLabExample != "" {
		clinicalLabSuffix = strings.ReplaceAll(suffixTemplate, "{example}", regionDoc.ClinicalLabExample)
	}

	resolvedTexts := make(map[string]string, len(mergedStrings))
	for k, text := range mergedStrings {
		text = strings.ReplaceAll(text, "{clinical_lab_suffix}", clinicalLabSuffix)
		text = strings.ReplaceAll(text, "{clinical_lab_accreditation}", regionDoc.ClinicalLabAccreditation)
		resolvedTexts[k] = text
	}

	resolvedDisclaimers := make(map[string]string, len(clinicalDoc.Disclaimers))
	for discID, rule := range clinicalDoc.Disclaimers {
		text, ok := resolvedTexts[rule.TextKey]
		if !ok {
			return nil, fmt.Errorf("disclaimer %q references missing locale key %q", discID, rule.TextKey)
		}
		resolvedDisclaimers[discID] = text
	}
	if err := validateAllTextReferences(
		clinicalDoc.ClinicalPolicy,
		licensesDoc.LicensesPolicy,
		networkDoc.NetworkLinksPolicy,
		privacyDoc.PrivacyRedactionPolicy,
		protection,
		resolvedTexts,
	); err != nil {
		return nil, err
	}

	resolved := &ResolvedPolicy{
		Clinical:            clinicalDoc.ClinicalPolicy,
		Limits:              limitsDoc.LimitsPolicy,
		Licenses:            licensesDoc.LicensesPolicy,
		Locale:              localeCode,
		NetworkLinks:        networkDoc.NetworkLinksPolicy,
		PrivacyRedaction:    privacyDoc.PrivacyRedactionPolicy,
		Protection:          protection,
		Region:              regionDoc.RegionOverlay,
		ResolvedDisclaimers: resolvedDisclaimers,
		ResolvedTexts:       resolvedTexts,
		SchemaVersion:       1,
	}
	normalizePolicyFloats(resolved)
	digest, err := ComputeDigest(resolved)
	if err != nil {
		return nil, err
	}
	resolved.Digest = digest
	return resolved, nil
}
