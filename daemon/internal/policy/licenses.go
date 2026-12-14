package policy

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
	"sync"
)

// ToolLicenseID identifies one tool licence rule in defaults/licenses.json.
type ToolLicenseID string

const (
	ToolLicenseCyrius    ToolLicenseID = "cyrius"
	ToolLicenseDorado    ToolLicenseID = "dorado"
	ToolLicenseGeneIobio ToolLicenseID = "gene_iobio"
	ToolLicenseParaphase ToolLicenseID = "paraphase"
)

var (
	// ErrUnknownResourceLicense is returned when a resource ID is not in licenses.json.
	ErrUnknownResourceLicense = errors.New("unknown resource license")
	// ErrLicenseAcceptanceRequired is returned when a gated tool install lacks explicit acceptance.
	ErrLicenseAcceptanceRequired = errors.New("license acceptance required")
	// ErrParaphasePlatformTagRequired is returned when PacBio-licensed Paraphase sees non-PacBio read groups.
	ErrParaphasePlatformTagRequired = errors.New("paraphase PacBio platform tag required")
	// ErrUseTypeDisallowed is returned when a resource or feature licence restricts the active use_type.
	ErrUseTypeDisallowed = errors.New("use type disallowed")
	// ErrInvalidUseType is returned when a use_type value is not recognized by central policy.
	ErrInvalidUseType = errors.New("invalid use type")
)

var resourceLicenseAliases = map[string]string{
	"gene-map":                "gene_map",
	"haplogrep:mitotree-rcrs": "mitotree_rcrs",
	"microarray-targets":      "microarray",
	"mitotree-rcrs":           "mitotree_rcrs",
	"ucsc-liftover-chains":    "ucsc_liftover_chains",
	"yleaf-ybrowse-positions": "yleaf_ybrowse_positions",
	"yleaf-yfull-tree":        "yleaf_yfull_tree",
}

var toolLicenseAliases = map[string]ToolLicenseID{
	"cyrius":         ToolLicenseCyrius,
	"tool:cyrius":    ToolLicenseCyrius,
	"health cyp2d6":  ToolLicenseCyrius,
	"dorado":         ToolLicenseDorado,
	"tool:dorado":    ToolLicenseDorado,
	"reads basecall": ToolLicenseDorado,
	"gene_iobio":     ToolLicenseGeneIobio,
	"gene-iobio":     ToolLicenseGeneIobio,
	"web:gene-iobio": ToolLicenseGeneIobio,
	"paraphase":      ToolLicenseParaphase,
	"tool:paraphase": ToolLicenseParaphase,
}

// UseRestriction describes the allowed use_type values and terms for a resource, tool, or score.
type UseRestriction struct {
	ID         string
	AllowedUse []UseType
	Summary    string
	LicenseURL string
}

var (
	pgsAttrRegexMu    sync.RWMutex
	pgsAttrRegexCache = map[string]*regexp.Regexp{}
)

func compilePGSAttributionRegex(pattern string) (*regexp.Regexp, error) {
	pgsAttrRegexMu.RLock()
	if cached, ok := pgsAttrRegexCache[pattern]; ok {
		pgsAttrRegexMu.RUnlock()
		return cached, nil
	}
	pgsAttrRegexMu.RUnlock()

	compiled, err := regexp.Compile("^(?:" + pattern + ")$")
	if err != nil {
		return nil, fmt.Errorf("compile pgs attribution license regex: %w", err)
	}
	pgsAttrRegexMu.Lock()
	if existing, ok := pgsAttrRegexCache[pattern]; ok {
		pgsAttrRegexMu.Unlock()
		return existing, nil
	}
	pgsAttrRegexCache[pattern] = compiled
	pgsAttrRegexMu.Unlock()
	return compiled, nil
}

// CanonicalResourceLicenseID resolves GUI/CLI dataset aliases to canonical licenses.json keys.
func CanonicalResourceLicenseID(resourceID string) string {
	trimmed := strings.TrimSpace(resourceID)
	if mapped, ok := resourceLicenseAliases[trimmed]; ok {
		return mapped
	}
	return trimmed
}

// ToolLicenses returns all managed and external tool licence policies.
func (p *ResolvedPolicy) ToolLicenses() ToolLicensesPolicy {
	if p == nil {
		return ToolLicensesPolicy{}
	}
	return p.Licenses.ToolLicenses
}

// DoradoLicense returns Dorado's ONT Public License acceptance policy.
func (p *ResolvedPolicy) DoradoLicense() DoradoLicensePolicy {
	if p == nil {
		return DoradoLicensePolicy{}
	}
	return p.Licenses.ToolLicenses.Dorado
}

// ParaphaseLicense returns Paraphase's dual BSD / PacBio licence constraints.
func (p *ResolvedPolicy) ParaphaseLicense() ParaphaseLicensePolicy {
	if p == nil {
		return ParaphaseLicensePolicy{}
	}
	return p.Licenses.ToolLicenses.Paraphase
}

// CyriusLicense returns Cyrius's PolyForm Strict non-bundling constraint.
func (p *ResolvedPolicy) CyriusLicense() CyriusLicensePolicy {
	if p == nil {
		return CyriusLicensePolicy{}
	}
	return p.Licenses.ToolLicenses.Cyrius
}

// GeneIobioLicense returns Frameshift Genomics terms for the optional gene.iobio hand-off.
func (p *ResolvedPolicy) GeneIobioLicense() GeneIobioLicensePolicy {
	if p == nil {
		return GeneIobioLicensePolicy{}
	}
	return p.Licenses.ToolLicenses.GeneIobio
}

// PgsCatalog returns PGS Catalog author-licence rules and curated non-NC score IDs.
func (p *ResolvedPolicy) PgsCatalog() PgsCatalogPolicy {
	if p == nil {
		return PgsCatalogPolicy{}
	}
	return p.Licenses.PgsCatalog
}

// RequireDoradoAcceptance enforces Dorado's explicit licence-acceptance gate.
func (p *ResolvedPolicy) RequireDoradoAcceptance(accepted bool) error {
	if p == nil {
		return fmt.Errorf("%w: dorado policy unavailable", ErrLicenseAcceptanceRequired)
	}
	dorado := p.Licenses.ToolLicenses.Dorado
	if dorado.RequiresAcceptance && !accepted {
		return fmt.Errorf(
			"%w: dorado is licensed under the %s: %s (%s)",
			ErrLicenseAcceptanceRequired,
			dorado.Name,
			dorado.Terms,
			dorado.URL,
		)
	}
	return nil
}

// ParaphaseEngineLicense returns the active Paraphase licence name for BSD vs PacBio opt-in runs.
func (p *ResolvedPolicy) ParaphaseEngineLicense(pacbioLicensed bool) string {
	if p == nil {
		return ""
	}
	if pacbioLicensed {
		return p.Licenses.ToolLicenses.Paraphase.PacBioLicense
	}
	return p.Licenses.ToolLicenses.Paraphase.BSDLicense
}

// ValidateParaphasePacBioPlatformTags verifies every read-group PL tag matches the PacBio requirement.
func (p *ResolvedPolicy) ValidateParaphasePacBioPlatformTags(tags []string) error {
	if p == nil {
		return fmt.Errorf("%w: paraphase policy unavailable", ErrParaphasePlatformTagRequired)
	}
	para := p.Licenses.ToolLicenses.Paraphase
	required := strings.ToUpper(strings.TrimSpace(para.PacBioRequiredPlatformTag))
	if len(tags) == 0 {
		return fmt.Errorf(
			"%w: the %s requires PL:%s on every input read group",
			ErrParaphasePlatformTagRequired,
			para.PacBioLicense,
			required,
		)
	}
	for _, tag := range tags {
		if strings.ToUpper(strings.TrimSpace(tag)) != required {
			return fmt.Errorf(
				"%w: the %s requires PL:%s on every input read group (found %q)",
				ErrParaphasePlatformTagRequired,
				para.PacBioLicense,
				required,
				tag,
			)
		}
	}
	return nil
}

// CyriusBundleAllowed reports whether central policy allows bundling Cyrius.
func (p *ResolvedPolicy) CyriusBundleAllowed() bool {
	if p == nil {
		return false
	}
	return p.Licenses.ToolLicenses.Cyrius.BundleAllowed
}

// CuratedPGSScore returns the curated non-NC PGS Catalog score ID for trait, if configured.
func (p *ResolvedPolicy) CuratedPGSScore(trait string) (string, bool) {
	if p == nil {
		return "", false
	}
	id, ok := p.Licenses.PgsCatalog.CuratedScores[strings.TrimSpace(trait)]
	return id, ok
}

// IsPGSAuthorLicense reports whether licenseText imposes PGS author terms beyond CC-BY-4.0 attribution.
func (p *ResolvedPolicy) IsPGSAuthorLicense(licenseText string) (bool, error) {
	if p == nil {
		return false, errors.New("policy unavailable")
	}
	text := strings.Join(strings.Fields(licenseText), " ")
	if text == "" {
		return false, nil
	}
	catalog := p.Licenses.PgsCatalog
	if strings.HasPrefix(text, catalog.DefaultLicense) {
		return false, nil
	}
	re, err := compilePGSAttributionRegex(catalog.AttributionLicenseRegex)
	if err != nil {
		return false, err
	}
	normalized := strings.TrimRight(strings.ToLower(text), ".")
	return !re.MatchString(normalized), nil
}

// ResourceLicense returns audited rights metadata for resourceID, or false when unknown.
func (p *ResolvedPolicy) ResourceLicense(resourceID string) (ResourceLicenseEntry, bool) {
	if p == nil {
		return ResourceLicenseEntry{}, false
	}
	canonical := CanonicalResourceLicenseID(resourceID)
	entry, ok := p.Licenses.ResourceLicenses[canonical]
	return entry, ok
}

// RequireResourceLicense returns audited rights metadata for resourceID or ErrUnknownResourceLicense.
func (p *ResolvedPolicy) RequireResourceLicense(resourceID string) (ResourceLicenseEntry, error) {
	entry, ok := p.ResourceLicense(resourceID)
	if !ok {
		return ResourceLicenseEntry{}, fmt.Errorf("%w: %q", ErrUnknownResourceLicense, resourceID)
	}
	return entry, nil
}

// ResourceLicenseSummary returns the localized audited rights summary for resourceID, or false when unknown.
func (p *ResolvedPolicy) ResourceLicenseSummary(resourceID string) (string, bool) {
	if p == nil {
		return "", false
	}
	canonical := CanonicalResourceLicenseID(resourceID)
	entry, ok := p.Licenses.ResourceLicenses[canonical]
	if !ok {
		return "", false
	}
	if localized, ok := p.ResolvedTexts["licenses.resource."+canonical+".summary"]; ok && localized != "" {
		return localized, true
	}
	return entry.Summary, true
}

// RequireResourceLicenseSummary returns the localized audited rights summary or ErrUnknownResourceLicense.
func (p *ResolvedPolicy) RequireResourceLicenseSummary(resourceID string) (string, error) {
	summary, ok := p.ResourceLicenseSummary(resourceID)
	if !ok {
		return "", fmt.Errorf("%w: %q", ErrUnknownResourceLicense, resourceID)
	}
	return summary, nil
}

// ResourceRedistributable reports whether resourceID is marked redistributable in licenses.json.
func (p *ResolvedPolicy) ResourceRedistributable(resourceID string) (bool, error) {
	entry, err := p.RequireResourceLicense(resourceID)
	if err != nil {
		return false, err
	}
	return entry.Redistributable, nil
}

// ReadinessTermsNotice returns the localized readiness terms-redistribution notice.
func (p *ResolvedPolicy) ReadinessTermsNotice() string {
	if p == nil {
		return ""
	}
	return p.ResolvedTexts[p.Licenses.ReadinessTermsNoticeKey]
}

// ResolveResourceLicenseSummary resolves a localized audited resource summary strictly offline.
func ResolveResourceLicenseSummary(resourceID, localeTag string) (string, error) {
	resolved, err := ResolveFor("default", localeTag)
	if err != nil {
		return "", err
	}
	return resolved.RequireResourceLicenseSummary(resourceID)
}

// ResolveReadinessTermsNotice resolves the localized readiness terms notice strictly offline.
func ResolveReadinessTermsNotice(localeTag string) (string, error) {
	resolved, err := ResolveFor("default", localeTag)
	if err != nil {
		return "", err
	}
	return resolved.ReadinessTermsNotice(), nil
}

// DefaultUseType returns the canonical default use_type (personal) from central policy.
func (p *ResolvedPolicy) DefaultUseType() UseType {
	if p == nil || p.Licenses.UseTypes.DefaultUseType == "" {
		return UseTypePersonal
	}
	return p.Licenses.UseTypes.DefaultUseType
}

// ParseUseType validates raw against the central ordered_use_types list (case-insensitively).
func (p *ResolvedPolicy) ParseUseType(raw string) (UseType, bool) {
	if p == nil {
		return "", false
	}
	cleaned := strings.ToLower(strings.TrimSpace(raw))
	for _, candidate := range p.Licenses.UseTypes.OrderedUseTypes {
		if string(candidate) == cleaned {
			return candidate, true
		}
	}
	return "", false
}

// UseRestriction looks up the central use-type rule for a resource, tool, or restricted PGS score.
func (p *ResolvedPolicy) UseRestriction(resourceOrFeatureID string) (UseRestriction, bool) {
	if p == nil {
		return UseRestriction{}, false
	}
	raw := strings.TrimSpace(resourceOrFeatureID)
	if raw == "" {
		return UseRestriction{}, false
	}
	canonical := CanonicalResourceLicenseID(raw)
	if entry, ok := p.Licenses.ResourceLicenses[canonical]; ok {
		allowed := append([]UseType(nil), entry.AllowedUse...)
		return UseRestriction{
			ID:         canonical,
			AllowedUse: allowed,
			Summary:    entry.Summary,
			LicenseURL: entry.LicenseURL,
		}, true
	}
	toolKey, ok := toolLicenseAliases[raw]
	if !ok {
		toolKey, ok = toolLicenseAliases[strings.ToLower(raw)]
	}
	if ok {
		tools := p.Licenses.ToolLicenses
		switch toolKey {
		case ToolLicenseCyrius:
			return UseRestriction{
				ID:         string(ToolLicenseCyrius),
				AllowedUse: append([]UseType(nil), tools.Cyrius.AllowedUse...),
				Summary:    tools.Cyrius.Note,
				LicenseURL: tools.Cyrius.LicenseURL,
			}, true
		case ToolLicenseDorado:
			return UseRestriction{
				ID:         string(ToolLicenseDorado),
				AllowedUse: append([]UseType(nil), tools.Dorado.AllowedUse...),
				Summary:    fmt.Sprintf("%s: %s.", tools.Dorado.Name, tools.Dorado.Terms),
				LicenseURL: tools.Dorado.URL,
			}, true
		case ToolLicenseGeneIobio:
			return UseRestriction{
				ID:         string(ToolLicenseGeneIobio),
				AllowedUse: append([]UseType(nil), tools.GeneIobio.AllowedUse...),
				Summary:    tools.GeneIobio.LicenseSummary,
				LicenseURL: tools.GeneIobio.LicenseURL,
			}, true
		case ToolLicenseParaphase:
			return UseRestriction{
				ID:         string(ToolLicenseParaphase),
				AllowedUse: append([]UseType(nil), tools.Paraphase.AllowedUse...),
				Summary:    fmt.Sprintf("Paraphase v%s (%s).", tools.Paraphase.PinnedBSDVersion, tools.Paraphase.BSDLicense),
				LicenseURL: tools.Paraphase.LicenseURL,
			}, true
		}
	}
	pgsKey := strings.TrimPrefix(raw, "pgs-score:")
	if score, ok := p.Licenses.PgsCatalog.RestrictedScores[pgsKey]; ok {
		return UseRestriction{
			ID:         pgsKey,
			AllowedUse: append([]UseType(nil), score.AllowedUse...),
			Summary:    score.Summary,
			LicenseURL: score.LicenseURL,
		}, true
	}
	return UseRestriction{}, false
}

// IsUseAllowed reports whether useType is permitted for resourceOrFeatureID.
func (p *ResolvedPolicy) IsUseAllowed(resourceOrFeatureID string, useType UseType) (bool, error) {
	if p == nil {
		return false, fmt.Errorf("%w: policy unavailable", ErrUnknownResourceLicense)
	}
	restriction, ok := p.UseRestriction(resourceOrFeatureID)
	if !ok {
		return false, fmt.Errorf("%w: %q", ErrUnknownResourceLicense, resourceOrFeatureID)
	}
	active := p.DefaultUseType()
	if strings.TrimSpace(string(useType)) != "" {
		parsed, valid := p.ParseUseType(string(useType))
		if !valid {
			return false, fmt.Errorf("%w: %q", ErrInvalidUseType, useType)
		}
		active = parsed
	}
	for _, allowed := range restriction.AllowedUse {
		if allowed == active {
			return true, nil
		}
	}
	return false, nil
}

// RequireAllowedUse refuses resourceOrFeatureID when useType is excluded by its licence.
func (p *ResolvedPolicy) RequireAllowedUse(resourceOrFeatureID string, useType UseType) error {
	allowed, err := p.IsUseAllowed(resourceOrFeatureID, useType)
	if err != nil {
		return err
	}
	if allowed {
		return nil
	}
	restriction, _ := p.UseRestriction(resourceOrFeatureID)
	active := p.DefaultUseType()
	if parsed, valid := p.ParseUseType(string(useType)); valid {
		active = parsed
	}
	allowedParts := make([]string, len(restriction.AllowedUse))
	for i, item := range restriction.AllowedUse {
		allowedParts[i] = string(item)
	}
	termsPart := ""
	if restriction.LicenseURL != "" {
		termsPart = " Terms: " + restriction.LicenseURL
	}
	return fmt.Errorf(
		"%w: %s is not available for use_type=%q (allowed: %s). Licence: %s%s",
		ErrUseTypeDisallowed,
		restriction.ID,
		active,
		strings.Join(allowedParts, ", "),
		restriction.Summary,
		termsPart,
	)
}
