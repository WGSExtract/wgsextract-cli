package policy

import (
	"errors"
	"fmt"
	"slices"
	"strings"
)

// YDnaSexGateMode classifies how a command applies Y-DNA sex gating.
type YDnaSexGateMode string

const (
	YDnaSexGateModeNone              YDnaSexGateMode = "none"
	YDnaSexGateModeWarnOnly          YDnaSexGateMode = "warn_only"
	YDnaSexGateModeBlockUnlessForced YDnaSexGateMode = "block_unless_forced"
)

// CohortMinimumsRequest carries optional caller-specified cohort disclosure overrides.
type CohortMinimumsRequest struct {
	MinSamples     *int
	MinAlleleCount *int
	MinCarriers    *int
	MinRelatedness *float64
}

// EffectiveCohortMinimums holds resolved cohort disclosure thresholds after regional floors.
type EffectiveCohortMinimums struct {
	MinSamples     int
	MinAlleleCount int
	MinCarriers    int
	MinRelatedness float64
}

var (
	// ErrDestructiveDisabled is returned when a destructive removal is attempted without opt-in.
	ErrDestructiveDisabled = errors.New("destructive removals disabled")
	// ErrLabFileProtected is returned when attempting to delete a non-generated/lab file.
	ErrLabFileProtected = errors.New("lab and original files are never deleted")
	// ErrConversionRequired is returned when source removal lacks lossless conversion evidence.
	ErrConversionRequired = errors.New("conversion verification required")
	// ErrBeaconBelowMinimums is returned when Beacon export fails cohort disclosure minimums.
	ErrBeaconBelowMinimums = errors.New("cohort below disclosure minimums")
)

// ProtectionPolicy returns the canonical protection policy section.
func (p *ResolvedPolicy) ProtectionPolicy() ProtectionPolicy {
	if p == nil {
		return ProtectionPolicy{}
	}
	return p.Protection
}

// DestructivePolicy returns destructive-action and lab-original protection rules.
func (p *ResolvedPolicy) DestructivePolicy() DestructivePolicy {
	if p == nil {
		return DestructivePolicy{}
	}
	return p.Protection.Destructive
}

// OnlineOnlyPolicy returns cloud-placeholder refusal rules.
func (p *ResolvedPolicy) OnlineOnlyPolicy() OnlineOnlyPolicy {
	if p == nil {
		return OnlineOnlyPolicy{}
	}
	return p.Protection.OnlineOnly
}

// FilesystemProtectionPolicy returns filesystem containment rules (UNC/symlink refusal).
func (p *ResolvedPolicy) FilesystemProtectionPolicy() FilesystemProtectionPolicy {
	if p == nil {
		return FilesystemProtectionPolicy{}
	}
	return p.Protection.Filesystem
}

// YDnaSexGatePolicy returns Y-DNA sex-gate rules (block_unless_forced vs warn_only).
func (p *ResolvedPolicy) YDnaSexGatePolicy() YDnaSexGatePolicy {
	if p == nil {
		return YDnaSexGatePolicy{}
	}
	return p.Protection.YDnaSexGate
}

// CohortDisclosurePolicy returns resolved cohort disclosure minimums including regional floors.
func (p *ResolvedPolicy) CohortDisclosurePolicy() CohortDisclosurePolicy {
	if p == nil {
		return CohortDisclosurePolicy{}
	}
	return p.Protection.CohortDisclosure
}

// CohortDisclosureFloor returns the active region's optional stricter cohort floor, if any.
func (p *ResolvedPolicy) CohortDisclosureFloor() *CohortDisclosureFloor {
	if p == nil || p.Region.CohortDisclosureFloor == nil {
		return nil
	}
	copyFloor := *p.Region.CohortDisclosureFloor
	return &copyFloor
}

// IsDeletableOrigin reports whether a library file's origin is eligible for confirmed deletion.
func (p *ResolvedPolicy) IsDeletableOrigin(origin string) bool {
	if p == nil || origin == "" || p.Protection.Destructive.DeletableOrigin == "" {
		return false
	}
	return origin == p.Protection.Destructive.DeletableOrigin
}

// RequireDeletableOrigin refuses deleting any non-generated/lab file with ErrLabFileProtected.
func (p *ResolvedPolicy) RequireDeletableOrigin(origin string) error {
	if p == nil {
		return fmt.Errorf("%w: protection policy unavailable", ErrLabFileProtected)
	}
	if !p.IsDeletableOrigin(origin) {
		if txt := p.LabFileProtectedText(); txt != "" {
			return fmt.Errorf("%w: %s", ErrLabFileProtected, txt)
		}
		return ErrLabFileProtected
	}
	return nil
}

// RequireDestructiveAllowed enforces destructive removal opt-in with ErrDestructiveDisabled.
func (p *ResolvedPolicy) RequireDestructiveAllowed(allowed bool) error {
	if p == nil || !allowed {
		return ErrDestructiveDisabled
	}
	return nil
}

// LabFileProtectedCode returns the canonical error code refusing deletion of lab/original files.
func (p *ResolvedPolicy) LabFileProtectedCode() string {
	if p == nil {
		return ""
	}
	return p.Protection.Destructive.LabFileProtectedCode
}

// LabFileProtectedText returns the localized lab-original protection notice.
func (p *ResolvedPolicy) LabFileProtectedText() string {
	if p == nil {
		return ""
	}
	return p.ResolvedTexts[p.Protection.Destructive.LabFileProtectedTextKey]
}

// DestructiveDisabledCode returns the canonical error code refusing disabled destructive actions.
func (p *ResolvedPolicy) DestructiveDisabledCode() string {
	if p == nil {
		return ""
	}
	return p.Protection.Destructive.DestructiveDisabledCode
}

// ConversionRequiredCode returns the canonical error code when conversion evidence is missing.
func (p *ResolvedPolicy) ConversionRequiredCode() string {
	if p == nil {
		return ""
	}
	return p.Protection.Destructive.ConversionRequiredCode
}

// ConversionRequiredStatus returns the required verification status before source removal.
func (p *ResolvedPolicy) ConversionRequiredStatus() string {
	if p == nil {
		return ""
	}
	return p.Protection.Destructive.ConversionRequiredStatus
}

// RequireConversionVerification checks confirmed flag and lossless verification status.
func (p *ResolvedPolicy) RequireConversionVerification(confirmed bool, status string, removable bool) error {
	if p == nil {
		return fmt.Errorf("%w: protection policy unavailable", ErrConversionRequired)
	}
	d := p.Protection.Destructive
	if d.ConversionRequiresConfirmed && !confirmed {
		return fmt.Errorf("%w: explicit confirmation required", ErrConversionRequired)
	}
	if status != d.ConversionRequiredStatus || !removable {
		return fmt.Errorf("%w: requires %q removable verification", ErrConversionRequired, d.ConversionRequiredStatus)
	}
	return nil
}

// ForbidDestructiveOneClickRerun reports whether destructive jobs forbid one-click rerun.
func (p *ResolvedPolicy) ForbidDestructiveOneClickRerun() bool {
	if p == nil {
		return true
	}
	return p.Protection.Destructive.ForbidDestructiveOneClickRerun
}

// OnlineOnlyRefusalCode returns the canonical error code refusing unapproved online-only reads.
func (p *ResolvedPolicy) OnlineOnlyRefusalCode() string {
	if p == nil {
		return ""
	}
	return p.Protection.OnlineOnly.RefusalCode
}

// ReferenceUnconfirmedCode returns the canonical error code when reference availability is unconfirmed.
func (p *ResolvedPolicy) ReferenceUnconfirmedCode() string {
	if p == nil {
		return ""
	}
	return p.Protection.OnlineOnly.ReferenceUnconfirmedCode
}

// OnlineOnlyRefusalHTTPStatus returns the HTTP status code for online-only refusals.
func (p *ResolvedPolicy) OnlineOnlyRefusalHTTPStatus() int {
	if p == nil {
		return 409
	}
	return p.Protection.OnlineOnly.RefusalHTTPStatus
}

// IsOnlineOnlyRefusalCode reports whether code matches file_online_only or reference_unconfirmed.
func (p *ResolvedPolicy) IsOnlineOnlyRefusalCode(code string) bool {
	if p == nil {
		return false
	}
	trimmed := strings.TrimSpace(code)
	oo := p.Protection.OnlineOnly
	return trimmed != "" && (trimmed == oo.RefusalCode || trimmed == oo.ReferenceUnconfirmedCode)
}

// RefuseUNCNetworkPaths reports whether UNC/network paths are refused on every OS.
func (p *ResolvedPolicy) RefuseUNCNetworkPaths() bool {
	if p == nil {
		return true
	}
	return p.Protection.Filesystem.RefuseUNCNetworkPaths
}

// RefuseSymlinkEscape reports whether symlink escapes outside allowed roots are refused.
func (p *ResolvedPolicy) RefuseSymlinkEscape() bool {
	if p == nil {
		return true
	}
	return p.Protection.Filesystem.RefuseSymlinkEscape
}

// IsYLineageCommand reports whether CLI command uses block-unless-forced Y-DNA sex gating.
func (p *ResolvedPolicy) IsYLineageCommand(command string) bool {
	if p == nil {
		return false
	}
	return slices.Contains(p.Protection.YDnaSexGate.BlockUnlessForcedCommands, strings.TrimSpace(command))
}

// IsYLineageOperation reports whether API operation uses block-unless-forced Y-DNA sex gating.
func (p *ResolvedPolicy) IsYLineageOperation(op string) bool {
	if p == nil {
		return false
	}
	return slices.Contains(p.Protection.YDnaSexGate.BlockUnlessForcedOperations, strings.TrimSpace(op))
}

// IsYSexBlockingConfidence reports whether (confidence, declared) is strong enough to gate Y-DNA.
func (p *ResolvedPolicy) IsYSexBlockingConfidence(confidence string, declared bool) bool {
	if p == nil {
		return false
	}
	blocking := p.Protection.YDnaSexGate.BlockingConfidences
	if declared && slices.Contains(blocking, "declared") {
		return true
	}
	return slices.Contains(blocking, strings.TrimSpace(confidence))
}

// YDnaGateModeForCommand classifies a CLI command into its owner-approved Y-DNA sex-gate mode.
// Owner-approved call #7 preserves block_unless_forced (lineage y*) vs warn_only (extract y/ymt).
func (p *ResolvedPolicy) YDnaGateModeForCommand(command, target string) YDnaSexGateMode {
	if p == nil {
		return YDnaSexGateModeNone
	}
	gate := p.Protection.YDnaSexGate
	normalized := strings.TrimSpace(command)
	if slices.Contains(gate.BlockUnlessForcedCommands, normalized) {
		return YDnaSexGateModeBlockUnlessForced
	}
	if slices.Contains(gate.WarnOnlyCommands, normalized) {
		trimmedTarget := strings.ToLower(strings.TrimSpace(target))
		if trimmedTarget == "" || slices.Contains(gate.WarnOnlyTargets, trimmedTarget) {
			return YDnaSexGateModeWarnOnly
		}
	}
	return YDnaSexGateModeNone
}

// EffectiveCohortMinimums resolves cohort disclosure minimums with optional regional floors.
// Owner-approved call #8 keeps 21 / 10 / 10 / 0.09 as global defaults while clamping explicit
// overrides up to any non-null regional floor in policy/regions/*.json.
func (p *ResolvedPolicy) EffectiveCohortMinimums(req CohortMinimumsRequest) EffectiveCohortMinimums {
	if p == nil {
		return EffectiveCohortMinimums{}
	}
	defaults := p.Protection.CohortDisclosure
	eff := EffectiveCohortMinimums{
		MinSamples:     defaults.MinSamples,
		MinAlleleCount: defaults.MinAlleleCount,
		MinCarriers:    defaults.MinCarriers,
		MinRelatedness: defaults.MinRelatedness,
	}
	if req.MinSamples != nil {
		eff.MinSamples = *req.MinSamples
	}
	if req.MinAlleleCount != nil {
		eff.MinAlleleCount = *req.MinAlleleCount
	}
	if req.MinCarriers != nil {
		eff.MinCarriers = *req.MinCarriers
	}
	if req.MinRelatedness != nil {
		eff.MinRelatedness = *req.MinRelatedness
	}
	if floor := p.Region.CohortDisclosureFloor; floor != nil {
		if floor.MinSamples != nil && eff.MinSamples < *floor.MinSamples {
			eff.MinSamples = *floor.MinSamples
		}
		if floor.MinAlleleCount != nil && eff.MinAlleleCount < *floor.MinAlleleCount {
			eff.MinAlleleCount = *floor.MinAlleleCount
		}
		if floor.MinCarriers != nil && eff.MinCarriers < *floor.MinCarriers {
			eff.MinCarriers = *floor.MinCarriers
		}
		if floor.MinRelatedness != nil && eff.MinRelatedness < *floor.MinRelatedness {
			eff.MinRelatedness = *floor.MinRelatedness
		}
	}
	return eff
}

// BeaconSensitiveWarning returns the localized Beacon aggregate sensitivity warning.
func (p *ResolvedPolicy) BeaconSensitiveWarning() string {
	if p == nil {
		return ""
	}
	return p.ResolvedTexts[p.Protection.CohortDisclosure.BeaconWarningKey]
}

// BeaconAllowsRelease enforces Beacon cohort-size disclosure minimums.
func (p *ResolvedPolicy) BeaconAllowsRelease(samples int, req CohortMinimumsRequest) error {
	if p == nil {
		return fmt.Errorf("%w: protection policy unavailable", ErrBeaconBelowMinimums)
	}
	eff := p.EffectiveCohortMinimums(req)
	if p.Protection.CohortDisclosure.BeaconRefuseBelowMinimums && samples < eff.MinSamples {
		return fmt.Errorf("%w: cohort size %d is below minimum %d", ErrBeaconBelowMinimums, samples, eff.MinSamples)
	}
	return nil
}

// ResolveLabFileProtectedText resolves the localized lab-original protection notice offline.
func ResolveLabFileProtectedText(localeTag string) (string, error) {
	resolved, err := ResolveFor("default", localeTag)
	if err != nil {
		return "", err
	}
	return resolved.LabFileProtectedText(), nil
}

// ResolveBeaconSensitiveWarning resolves the localized Beacon sensitivity warning offline.
func ResolveBeaconSensitiveWarning(localeTag string) (string, error) {
	resolved, err := ResolveFor("default", localeTag)
	if err != nil {
		return "", err
	}
	return resolved.BeaconSensitiveWarning(), nil
}

// ResolveCohortDisclosure resolves cohort disclosure minimums for (regionOverride, localeTag) offline.
func ResolveCohortDisclosure(regionOverride, localeTag string) (CohortDisclosurePolicy, error) {
	resolved, err := ResolveFor(regionOverride, localeTag)
	if err != nil {
		return CohortDisclosurePolicy{}, err
	}
	return resolved.CohortDisclosurePolicy(), nil
}
