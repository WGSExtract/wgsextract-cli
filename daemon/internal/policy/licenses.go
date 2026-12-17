package policy

import (
	"errors"
	"fmt"
	"net/url"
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
	"ancestry-ref":            "ancestry",
	"benchmark-ont-hg002":     "benchmark_ont_hg002",
	"clair3-models-rerio":     "clair3_models_rerio",
	"gene-map":                "gene_map",
	"gerp-hg19":               "gerp_hg19",
	"gerp-hg38":               "gerp_hg38",
	"gnomad-v2.1.1":           "gnomad_v2",
	"gnomad-v4.1":             "gnomad_v4",
	"haplogrep:mitotree-rcrs": "mitotree_rcrs",
	"microarray-targets":      "microarray",
	"mitotree-rcrs":           "mitotree_rcrs",
	"ucsc-liftover-chains":    "ucsc_liftover_chains",
	"yleaf-theytree":          "yleaf_theytree",
	"yleaf-ybrowse-positions": "yleaf_ybrowse_positions",
	"yleaf-yfull-tree":        "yleaf_yfull_tree",
	"yleaf:theytree":          "yleaf_theytree",
	"yleaf:yfull-positions":   "yleaf_ybrowse_positions",
	"yleaf:yfull-tree":        "yleaf_yfull_tree",
}

func validateResourceLicenseEntries(entries map[string]ResourceLicenseEntry) error {
	for id, entry := range entries {
		if entry.UseStatus == LicenseStatusUnverified {
			if len(entry.AllowedUse) > 0 {
				return fmt.Errorf("unverified resource license %q must not declare allowed_use", id)
			}
			if entry.CommercialStatus == CommercialStatusAllowed {
				return fmt.Errorf("unverified resource license %q cannot have commercial_status=allowed", id)
			}
			continue
		}
		if len(entry.AllowedUse) == 0 {
			return fmt.Errorf("verified resource license %q must declare non-empty allowed_use", id)
		}
		hasCommercial := false
		for _, item := range entry.AllowedUse {
			if item == UseTypeCommercial {
				hasCommercial = true
				break
			}
		}
		expected := CommercialStatusRestricted
		if hasCommercial {
			expected = CommercialStatusAllowed
		}
		if entry.CommercialStatus != expected {
			return fmt.Errorf("resource license %q commercial_status=%q contradicts allowed_use", id, entry.CommercialStatus)
		}
	}
	return nil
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
	ID               string
	AllowedUse       []UseType
	Summary          string
	LicenseURL       string
	UseStatus        LicenseStatus
	CommercialStatus CommercialStatus
}

// DecisionFor computes the tri-state policy decision for active use_type.
func (r UseRestriction) DecisionFor(active UseType) UseDecision {
	if r.UseStatus == LicenseStatusVerified {
		for _, allowed := range r.AllowedUse {
			if allowed == active {
				return UseDecisionAllowed
			}
		}
		return UseDecisionDisallowed
	}
	if active == UseTypeCommercial && r.CommercialStatus == CommercialStatusRestricted {
		return UseDecisionDisallowed
	}
	return UseDecisionUnverified
}

func commercialStatusFromAllowed(allowed []UseType) CommercialStatus {
	for _, item := range allowed {
		if item == UseTypeCommercial {
			return CommercialStatusAllowed
		}
	}
	return CommercialStatusRestricted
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
			ID:               canonical,
			AllowedUse:       allowed,
			Summary:          entry.Summary,
			LicenseURL:       entry.LicenseURL,
			UseStatus:        entry.UseStatus,
			CommercialStatus: entry.CommercialStatus,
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
				ID:               string(ToolLicenseCyrius),
				AllowedUse:       append([]UseType(nil), tools.Cyrius.AllowedUse...),
				Summary:          tools.Cyrius.Note,
				LicenseURL:       tools.Cyrius.LicenseURL,
				UseStatus:        LicenseStatusVerified,
				CommercialStatus: commercialStatusFromAllowed(tools.Cyrius.AllowedUse),
			}, true
		case ToolLicenseDorado:
			return UseRestriction{
				ID:               string(ToolLicenseDorado),
				AllowedUse:       append([]UseType(nil), tools.Dorado.AllowedUse...),
				Summary:          fmt.Sprintf("%s: %s.", tools.Dorado.Name, tools.Dorado.Terms),
				LicenseURL:       tools.Dorado.URL,
				UseStatus:        LicenseStatusVerified,
				CommercialStatus: commercialStatusFromAllowed(tools.Dorado.AllowedUse),
			}, true
		case ToolLicenseGeneIobio:
			return UseRestriction{
				ID:               string(ToolLicenseGeneIobio),
				AllowedUse:       append([]UseType(nil), tools.GeneIobio.AllowedUse...),
				Summary:          tools.GeneIobio.LicenseSummary,
				LicenseURL:       tools.GeneIobio.LicenseURL,
				UseStatus:        LicenseStatusVerified,
				CommercialStatus: commercialStatusFromAllowed(tools.GeneIobio.AllowedUse),
			}, true
		case ToolLicenseParaphase:
			return UseRestriction{
				ID:               string(ToolLicenseParaphase),
				AllowedUse:       append([]UseType(nil), tools.Paraphase.AllowedUse...),
				Summary:          fmt.Sprintf("Paraphase v%s (%s).", tools.Paraphase.PinnedBSDVersion, tools.Paraphase.BSDLicense),
				LicenseURL:       tools.Paraphase.LicenseURL,
				UseStatus:        LicenseStatusVerified,
				CommercialStatus: commercialStatusFromAllowed(tools.Paraphase.AllowedUse),
			}, true
		}
	}
	pgsKey := strings.TrimPrefix(raw, "pgs-score:")
	if score, ok := p.Licenses.PgsCatalog.RestrictedScores[pgsKey]; ok {
		return UseRestriction{
			ID:               pgsKey,
			AllowedUse:       append([]UseType(nil), score.AllowedUse...),
			Summary:          score.Summary,
			LicenseURL:       score.LicenseURL,
			UseStatus:        LicenseStatusVerified,
			CommercialStatus: commercialStatusFromAllowed(score.AllowedUse),
		}, true
	}
	return UseRestriction{}, false
}

// UsePolicyDecision returns the tri-state policy decision ("allowed", "disallowed", or "unverified").
func (p *ResolvedPolicy) UsePolicyDecision(resourceOrFeatureID string, useType UseType) (UseDecision, error) {
	if p == nil {
		return "", fmt.Errorf("%w: policy unavailable", ErrUnknownResourceLicense)
	}
	restriction, ok := p.UseRestriction(resourceOrFeatureID)
	if !ok {
		return "", fmt.Errorf("%w: %q", ErrUnknownResourceLicense, resourceOrFeatureID)
	}
	active := p.DefaultUseType()
	if strings.TrimSpace(string(useType)) != "" {
		parsed, valid := p.ParseUseType(string(useType))
		if !valid {
			return "", fmt.Errorf("%w: %q", ErrInvalidUseType, useType)
		}
		active = parsed
	}
	return restriction.DecisionFor(active), nil
}

// IsUseAllowed reports whether useType has a verified grant for resourceOrFeatureID.
// Unverified entries return false so callers never receive a false-affirmative grant.
func (p *ResolvedPolicy) IsUseAllowed(resourceOrFeatureID string, useType UseType) (bool, error) {
	decision, err := p.UsePolicyDecision(resourceOrFeatureID, useType)
	if err != nil {
		return false, err
	}
	return decision == UseDecisionAllowed, nil
}

// RequireAllowedUse refuses resourceOrFeatureID when useType is disallowed by its licence.
// Unverified entries without a verified commercial restriction are not blocked.
func (p *ResolvedPolicy) RequireAllowedUse(resourceOrFeatureID string, useType UseType) error {
	decision, err := p.UsePolicyDecision(resourceOrFeatureID, useType)
	if err != nil {
		return err
	}
	if decision != UseDecisionDisallowed {
		return nil
	}
	restriction, _ := p.UseRestriction(resourceOrFeatureID)
	active := p.DefaultUseType()
	if parsed, valid := p.ParseUseType(string(useType)); valid {
		active = parsed
	}
	allowedPart := " (commercial use restricted; conversion terms unverified)"
	if len(restriction.AllowedUse) > 0 {
		allowedParts := make([]string, len(restriction.AllowedUse))
		for i, item := range restriction.AllowedUse {
			allowedParts[i] = string(item)
		}
		allowedPart = fmt.Sprintf(" (allowed: %s)", strings.Join(allowedParts, ", "))
	}
	termsPart := ""
	if restriction.LicenseURL != "" {
		termsPart = " Terms: " + restriction.LicenseURL
	}
	return fmt.Errorf(
		"%w: %s is not available for use_type=%q%s. Licence: %s%s",
		ErrUseTypeDisallowed,
		restriction.ID,
		active,
		allowedPart,
		restriction.Summary,
		termsPart,
	)
}

// LicenseTermsURL validates that raw is an exact licence terms URL listed in
// policy/defaults/licenses.json (resource licences, tool licences, or restricted PGS scores).
func (p *ResolvedPolicy) LicenseTermsURL(raw string) (*url.URL, bool) {
	if p == nil || strings.TrimSpace(raw) == "" {
		return nil, false
	}
	matched := false
	for _, entry := range p.Licenses.ResourceLicenses {
		if entry.LicenseURL != "" && entry.LicenseURL == raw {
			matched = true
			break
		}
	}
	if !matched {
		tools := p.Licenses.ToolLicenses
		switch raw {
		case tools.Cyrius.LicenseURL, tools.Dorado.URL, tools.GeneIobio.LicenseURL, tools.Paraphase.LicenseURL:
			matched = true
		}
	}
	if !matched {
		for _, score := range p.Licenses.PgsCatalog.RestrictedScores {
			if score.LicenseURL != "" && score.LicenseURL == raw {
				matched = true
				break
			}
		}
	}
	if !matched {
		return nil, false
	}
	parsed, err := url.Parse(raw)
	if err != nil || (parsed.Scheme != "https" && parsed.Scheme != "http") || parsed.Host == "" {
		return nil, false
	}
	return parsed, true
}
