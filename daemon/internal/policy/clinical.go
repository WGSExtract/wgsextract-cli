package policy

import (
	"errors"
	"fmt"
	"strings"
	"sync"
)

// ClinicalDisclaimerID identifies one canonical disclaimer in defaults/clinical.json.
type ClinicalDisclaimerID string

const (
	DisclaimerACMG                        ClinicalDisclaimerID = "acmg"
	DisclaimerAdmixturePopulations        ClinicalDisclaimerID = "admixture_populations"
	DisclaimerConfidence                  ClinicalDisclaimerID = "confidence"
	DisclaimerMedicationNotPrescription   ClinicalDisclaimerID = "medication_not_prescription"
	DisclaimerMedicationReview            ClinicalDisclaimerID = "medication_review"
	DisclaimerMitochondrialAdvisory       ClinicalDisclaimerID = "mitochondrial_advisory"
	DisclaimerMitochondrialAminoglycoside ClinicalDisclaimerID = "mitochondrial_aminoglycoside"
	DisclaimerMitochondrialDisease        ClinicalDisclaimerID = "mitochondrial_disease"
	DisclaimerPanel                       ClinicalDisclaimerID = "panel"
	DisclaimerPGS                         ClinicalDisclaimerID = "pgs"
	DisclaimerReportNotDiagnosis          ClinicalDisclaimerID = "report_not_diagnosis"
	DisclaimerReportResearchOnly          ClinicalDisclaimerID = "report_research_only"
	DisclaimerTargetCNVScreening          ClinicalDisclaimerID = "target_cnv_screening"
)

// ErrUnknownClinicalDisclaimer is returned when a requested disclaimer ID is not in policy.
var ErrUnknownClinicalDisclaimer = errors.New("unknown clinical disclaimer")

// HealthGateText holds resolved localized HealthGate copy from central policy.
type HealthGateText struct {
	Title       string
	Body        string
	Once        string
	Acknowledge string
}

type resolvedPolicyCacheKey struct {
	region RegionCode
	locale LocaleCode
}

var (
	resolvedPolicyCacheMu sync.RWMutex
	resolvedPolicyCache   = map[resolvedPolicyCacheKey]*ResolvedPolicy{}
)

// healthOpTaskMap maps canonical API operation names to their GUI task ID so
// IsHealthGatedOp stays aligned with clinical.health_gate.gated_tasks.
var healthOpTaskMap = map[string]string{
	"report/make":            "personal-report",
	"report/diff":            "report-changes",
	"health/pgx":             "medicines",
	"annotate/pharmgkb":      "medicines",
	"health/pgs":             "pgs",
	"lookup/gene":            "gene",
	"lookup/variant":         "gene",
	"annotate/clinvar":       "annotate",
	"annotate/vep":           "annotate",
	"annotate/gnomad":        "annotate",
	"annotate/revel":         "annotate",
	"annotate/alphamissense": "annotate",
	"annotate/cadd":          "annotate",
	"annotate/spliceai":      "annotate",
	"annotate/gerp":          "annotate",
	"annotate/phylop":        "annotate",
	"vcf/export":             "annotate",
	"vcf/filter":             "annotate",
	"health/acmg":            "annotate",
	"annotate/gnomad-sv":     "annotate",
	"annotate/gtex":          "annotate",
	"annotate/regulatory":    "annotate",
	"health/hla":             "gene-typing",
	"health/cyp2d6":          "gene-typing",
	"health/smn":             "gene-typing",
	"health/repeats":         "gene-typing",
	"health/paralogs":        "gene-typing",
	"health/target-cnv":      "gene-typing",
	"health/panel/audit":     "panel-audit",
	"health/panel/check":     "panel-audit",
	"ancestry/roh":           "roh",
}

// ResolveFor resolves and caches the embedded canonical policy strictly offline
// for (regionOverride, localeTag). Empty regionOverride derives from localeTag
// (or SystemLocaleTag when localeTag is also empty); never uses network or GeoIP.
func ResolveFor(regionOverride, localeTag string) (*ResolvedPolicy, error) {
	effectiveLocale := localeTag
	if strings.TrimSpace(effectiveLocale) == "" {
		effectiveLocale = SystemLocaleTag()
	}
	regionCode, err := DetectRegion(effectiveLocale, regionOverride)
	if err != nil {
		return nil, err
	}
	localeCode, err := NormalizeLocale(effectiveLocale)
	if err != nil {
		return nil, err
	}
	key := resolvedPolicyCacheKey{region: regionCode, locale: localeCode}
	resolvedPolicyCacheMu.RLock()
	if cached, ok := resolvedPolicyCache[key]; ok {
		resolvedPolicyCacheMu.RUnlock()
		return cached, nil
	}
	resolvedPolicyCacheMu.RUnlock()

	resolved, err := LoadDefault(Options{
		OSLocale:     "en",
		PolicyRegion: string(regionCode),
		Locale:       string(localeCode),
	})
	if err != nil {
		return nil, err
	}
	resolvedPolicyCacheMu.Lock()
	if existing, ok := resolvedPolicyCache[key]; ok {
		resolvedPolicyCacheMu.Unlock()
		return existing, nil
	}
	resolvedPolicyCache[key] = resolved
	resolvedPolicyCacheMu.Unlock()
	return resolved, nil
}

// ResolveClinicalDisclaimer resolves a clinical disclaimer through the offline
// (regionOverride, localeTag) policy cascade.
func ResolveClinicalDisclaimer(id ClinicalDisclaimerID, regionOverride, localeTag string) (string, error) {
	resolved, err := ResolveFor(regionOverride, localeTag)
	if err != nil {
		return "", err
	}
	return resolved.RequireClinicalDisclaimer(id)
}

// ClinicalDisclaimer returns the resolved disclaimer text for id, or false when unknown.
func (p *ResolvedPolicy) ClinicalDisclaimer(id ClinicalDisclaimerID) (string, bool) {
	if p == nil {
		return "", false
	}
	text, ok := p.ResolvedDisclaimers[string(id)]
	return text, ok
}

// RequireClinicalDisclaimer returns the resolved disclaimer text for id or ErrUnknownClinicalDisclaimer.
func (p *ResolvedPolicy) RequireClinicalDisclaimer(id ClinicalDisclaimerID) (string, error) {
	text, ok := p.ClinicalDisclaimer(id)
	if !ok {
		return "", fmt.Errorf("%w: %q", ErrUnknownClinicalDisclaimer, string(id))
	}
	return text, nil
}

// ClinicalDisclaimerRule returns the disclaimer metadata rule for id, or false when unknown.
func (p *ResolvedPolicy) ClinicalDisclaimerRule(id ClinicalDisclaimerID) (DisclaimerRule, bool) {
	if p == nil {
		return DisclaimerRule{}, false
	}
	rule, ok := p.Clinical.Disclaimers[string(id)]
	return rule, ok
}

// ClinicalDisclaimerRequiresOptIn reports whether id requires an explicit opt-in flag.
func (p *ResolvedPolicy) ClinicalDisclaimerRequiresOptIn(id ClinicalDisclaimerID) bool {
	rule, ok := p.ClinicalDisclaimerRule(id)
	return ok && rule.RequiresOptIn
}

// ConfidenceDisclaimer returns the region- and locale-resolved variant-confidence disclaimer.
func (p *ResolvedPolicy) ConfidenceDisclaimer() string {
	text, _ := p.ClinicalDisclaimer(DisclaimerConfidence)
	return text
}

// MitochondrialAdvisory returns the region- and locale-resolved mitochondrial advisory.
func (p *ResolvedPolicy) MitochondrialAdvisory() string {
	text, _ := p.ClinicalDisclaimer(DisclaimerMitochondrialAdvisory)
	return text
}

// ClinicalLabAccreditation returns the active region's clinical laboratory accreditation wording.
func (p *ResolvedPolicy) ClinicalLabAccreditation() string {
	if p == nil {
		return ""
	}
	return p.Region.ClinicalLabAccreditation
}

// ClinicalLabExample returns the active region's optional accreditation example (empty for default).
func (p *ResolvedPolicy) ClinicalLabExample() string {
	if p == nil {
		return ""
	}
	return p.Region.ClinicalLabExample
}

// IsHealthGatedTask reports whether taskID requires HealthGate acknowledgement.
func (p *ResolvedPolicy) IsHealthGatedTask(taskID string) bool {
	if p == nil {
		return false
	}
	trimmed := strings.TrimSpace(taskID)
	for _, gated := range p.Clinical.HealthGate.GatedTasks {
		if gated == trimmed {
			return true
		}
	}
	return false
}

// IsUngatedAdvancedTask reports whether taskID is explicitly kept ungated in the advanced group.
func (p *ResolvedPolicy) IsUngatedAdvancedTask(taskID string) bool {
	if p == nil {
		return false
	}
	trimmed := strings.TrimSpace(taskID)
	for _, ungated := range p.Clinical.HealthGate.UngatedAdvancedTasks {
		if ungated == trimmed {
			return true
		}
	}
	return false
}

// HealthGateTaskForOp returns the canonical GUI task ID associated with op, if any.
func HealthGateTaskForOp(op string) (string, bool) {
	trimmed := strings.TrimSpace(op)
	taskID, ok := healthOpTaskMap[trimmed]
	return taskID, ok
}

// IsHealthGatedOp reports whether op belongs to a task gated by HealthGate.
func (p *ResolvedPolicy) IsHealthGatedOp(op string) bool {
	taskID, ok := HealthGateTaskForOp(op)
	if !ok {
		return false
	}
	return p.IsHealthGatedTask(taskID)
}

// HealthGateConsentVersion returns the required positive integer HealthGate consent_version.
func (p *ResolvedPolicy) HealthGateConsentVersion() int {
	if p == nil {
		return 0
	}
	return p.Clinical.HealthGate.ConsentVersion
}

// HealthGateStorageKey returns the canonical client storage key for HealthGate acknowledgement.
func (p *ResolvedPolicy) HealthGateStorageKey() string {
	if p == nil {
		return ""
	}
	return p.Clinical.HealthGate.StorageKey
}

// HealthGateAcknowledged reports whether acknowledgedVersion satisfies HealthGate's consent_version.
func (p *ResolvedPolicy) HealthGateAcknowledged(acknowledgedVersion int) bool {
	if p == nil {
		return false
	}
	required := p.Clinical.HealthGate.ConsentVersion
	return required > 0 && acknowledgedVersion >= required
}

// HealthGateTexts returns the resolved localized HealthGate UI strings for this policy snapshot.
func (p *ResolvedPolicy) HealthGateTexts() HealthGateText {
	if p == nil {
		return HealthGateText{}
	}
	hg := p.Clinical.HealthGate
	return HealthGateText{
		Title:       p.ResolvedTexts[hg.TitleTextKey],
		Body:        p.ResolvedTexts[hg.BodyTextKey],
		Once:        p.ResolvedTexts[hg.OnceTextKey],
		Acknowledge: p.ResolvedTexts[hg.AcknowledgeTextKey],
	}
}
