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
	"path/filepath"
	"runtime"
	"strings"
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
)

// SystemLocaleTag reads the local POSIX locale tag strictly offline (never GeoIP).
func SystemLocaleTag() string {
	for _, key := range []string{"LC_ALL", "LC_MESSAGES", "LANG"} {
		if value := strings.TrimSpace(os.Getenv(key)); value != "" {
			return value
		}
	}
	return ""
}

func stripLocaleModifiers(tag string) string {
	clean := strings.TrimSpace(tag)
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

func extractRegionSubtag(localeTag string) string {
	clean := stripLocaleModifiers(localeTag)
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
// It never uses network requests or GeoIP.
func DetectRegion(localeTag, policyRegionOverride string) (RegionCode, error) {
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
	country := extractRegionSubtag(localeTag)
	if country == "" {
		return RegionDefault, nil
	}
	return mapCountryToRegion(country), nil
}

// NormalizeLocale maps a BCP-47 / POSIX locale tag to a supported policy locale.
func NormalizeLocale(localeTag string) LocaleCode {
	clean := strings.ToLower(stripLocaleModifiers(localeTag))
	if clean == "" || clean == "c" || clean == "posix" {
		return LocaleEN
	}
	if exact, ok := localeExact[clean]; ok {
		return exact
	}
	primary, _, _ := strings.Cut(clean, "-")
	if mapped, ok := localePrimary[primary]; ok {
		return mapped
	}
	return LocaleEN
}

// DefaultPolicyDir locates the canonical policy/ directory relative to the working tree or source root.
func DefaultPolicyDir() (string, error) {
	candidates := make([]string, 0, 4)
	if wd, err := os.Getwd(); err == nil {
		candidates = append(candidates,
			filepath.Join(wd, "policy"),
			filepath.Join(wd, "..", "policy"),
		)
	}
	if exe, err := os.Executable(); err == nil {
		exeDir := filepath.Dir(exe)
		candidates = append(candidates,
			filepath.Join(exeDir, "policy"),
			filepath.Join(exeDir, "..", "policy"),
		)
	}
	if _, file, _, ok := runtime.Caller(0); ok {
		repoRoot := filepath.Clean(filepath.Join(filepath.Dir(file), "..", "..", ".."))
		candidates = append(candidates, filepath.Join(repoRoot, "policy"))
	}
	for _, candidate := range candidates {
		probe := filepath.Join(candidate, "defaults", "clinical.json")
		if info, err := os.Stat(probe); err == nil && !info.IsDir() {
			return filepath.Clean(candidate), nil
		}
	}
	return "", fmt.Errorf("canonical policy directory not found")
}

func decodeStrictJSON[T any](fsys fs.FS, relPath, expectedKind string, dst *T, header *documentHeader) error {
	data, err := fs.ReadFile(fsys, relPath)
	if err != nil {
		return fmt.Errorf("read %s: %w", relPath, err)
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
		cd.MinRelatedness = *floor.MinRelatedness
	}
	if floor.MinSamples != nil && *floor.MinSamples > cd.MinSamples {
		cd.MinSamples = *floor.MinSamples
	}
	protection.CohortDisclosure = cd
	return protection
}

// CanonicalJSON serializes a resolved policy (excluding Digest) to canonical compact UTF-8 JSON.
func CanonicalJSON(p *ResolvedPolicy) ([]byte, error) {
	payload := canonicalPolicyPayload{
		Clinical:            p.Clinical,
		Limits:              p.Limits,
		Licenses:            p.Licenses,
		Locale:              p.Locale,
		NetworkLinks:        p.NetworkLinks,
		PrivacyRedaction:    p.PrivacyRedaction,
		Protection:          p.Protection,
		Region:              p.Region,
		ResolvedDisclaimers: p.ResolvedDisclaimers,
		ResolvedTexts:       p.ResolvedTexts,
		SchemaVersion:       p.SchemaVersion,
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

// LoadFromDir loads and resolves policy files from a filesystem directory.
func LoadFromDir(dir string, opts Options) (*ResolvedPolicy, error) {
	return LoadFromFS(os.DirFS(dir), opts)
}

// LoadDefault locates policy/ automatically and resolves it with opts.
func LoadDefault(opts Options) (*ResolvedPolicy, error) {
	dir, err := DefaultPolicyDir()
	if err != nil {
		return nil, err
	}
	return LoadFromDir(dir, opts)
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
	localeCode := NormalizeLocale(localeSource)

	var clinicalDoc clinicalDocument
	if err := decodeStrictJSON(fsys, "defaults/clinical.json", "clinical", &clinicalDoc, &clinicalDoc.documentHeader); err != nil {
		return nil, err
	}
	var licensesDoc licensesDocument
	if err := decodeStrictJSON(fsys, "defaults/licenses.json", "licenses", &licensesDoc, &licensesDoc.documentHeader); err != nil {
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

	clinicalLabSuffix := ""
	if regionDoc.ClinicalLabExample != "" {
		suffixTemplate := mergedStrings["clinical.lab_example_suffix"]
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
	digest, err := ComputeDigest(resolved)
	if err != nil {
		return nil, err
	}
	resolved.Digest = digest
	return resolved, nil
}
