package policy

import (
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"unicode/utf8"
)

// NetworkPreference is the user's configured desktop network mode preference.
type NetworkPreference string

const (
	NetworkPreferenceAutomatic NetworkPreference = "automatic"
	NetworkPreferenceOff       NetworkPreference = "off"
	NetworkPreferenceLow       NetworkPreference = "low"
	NetworkPreferenceFull      NetworkPreference = "full"
)

// NetworkCost describes the OS-detected network metering state.
type NetworkCost string

const (
	NetworkCostConstrained   NetworkCost = "constrained"
	NetworkCostUnconstrained NetworkCost = "unconstrained"
	NetworkCostUnknown       NetworkCost = "unknown"
)

// NetworkActivity identifies an outbound desktop activity gated by network policy.
type NetworkActivity string

const (
	NetworkActivityExplicit        NetworkActivity = "explicit"
	NetworkActivityExternal        NetworkActivity = "external"
	NetworkActivityStartupSetup    NetworkActivity = "startup-setup"
	NetworkActivityStartupUpdate   NetworkActivity = "startup-update"
	NetworkActivityStartupDownload NetworkActivity = "startup-download"
)

// NetworkSettings captures the desktop network consent and mode choices.
type NetworkSettings struct {
	Consent           DesktopConsentState
	AllowUpdateChecks bool
	Mode              NetworkPreference
	DetectedCost      NetworkCost
}

// ErrNetworkActivityDenied is returned when desktop network policy blocks an activity.
var ErrNetworkActivityDenied = errors.New("this operation is not allowed by the Network mode setting")

// LineageKind distinguishes Y-DNA and mtDNA haplogroup trees.
type LineageKind string

const (
	LineageKindY  LineageKind = "y"
	LineageKindMt LineageKind = "mt"
)

// LineageExternalLink represents one canonical public haplogroup link.
type LineageExternalLink struct {
	ID    string
	Label string
	Href  string
}

var diagnosticFragmentRe = regexp.MustCompile(`^[a-z][a-z0-9_]*$`)

// ParseNetworkMode parses a canonical network mode defined by policy.
func (p *ResolvedPolicy) ParseNetworkMode(raw string) (NetworkMode, bool) {
	trimmed := NetworkMode(strings.ToLower(strings.TrimSpace(raw)))
	for _, candidate := range p.NetworkLinks.NetworkModes.OrderedModes {
		if trimmed == candidate {
			return candidate, true
		}
	}
	return "", false
}

// NetworkModeRank returns the restrictiveness rank from policy (0 = off, fail-closed on unknown).
func (p *ResolvedPolicy) NetworkModeRank(mode NetworkMode) int {
	for rank, candidate := range p.NetworkLinks.NetworkModes.OrderedModes {
		if mode == candidate {
			return rank
		}
	}
	return 0
}

// MoreRestrictiveNetworkMode returns the stricter of two network modes.
func (p *ResolvedPolicy) MoreRestrictiveNetworkMode(first, second NetworkMode) NetworkMode {
	if p.NetworkModeRank(first) <= p.NetworkModeRank(second) {
		return first
	}
	return second
}

// EffectiveNetworkMode computes the active desktop network mode matching gui/app/shared/network-settings.ts.
func (p *ResolvedPolicy) EffectiveNetworkMode(settings NetworkSettings) NetworkMode {
	modes := p.NetworkLinks.NetworkModes
	consent := settings.Consent
	if consent == "" {
		consent = modes.DefaultDesktopConsent
	}
	if consent == modes.DefaultDesktopConsent {
		return modes.PendingEffectiveMode
	}
	if settings.Mode != "" && settings.Mode != NetworkPreferenceAutomatic {
		if parsed, ok := p.ParseNetworkMode(string(settings.Mode)); ok {
			return parsed
		}
	}
	if settings.DetectedCost == NetworkCostUnconstrained {
		return NetworkModeFull
	}
	return NetworkModeLow
}

// NetworkAllowed checks whether settings permit activity, matching gui/app/shared/network-settings.ts.
func (p *ResolvedPolicy) NetworkAllowed(settings NetworkSettings, activity NetworkActivity) bool {
	modes := p.NetworkLinks.NetworkModes
	consent := settings.Consent
	if consent == "" {
		consent = modes.DefaultDesktopConsent
	}
	if consent == modes.DefaultDesktopConsent {
		return false
	}
	if activity == NetworkActivityExplicit {
		return true
	}
	mode := p.EffectiveNetworkMode(settings)
	if mode == NetworkModeOff {
		return false
	}
	if activity == NetworkActivityExternal {
		return true
	}
	if activity == NetworkActivityStartupSetup {
		return consent == DesktopConsentAccepted && mode == NetworkModeFull
	}
	return settings.AllowUpdateChecks && (mode == NetworkModeFull || activity == NetworkActivityStartupUpdate)
}

// RequireNetworkActivity enforces NetworkAllowed and returns ErrNetworkActivityDenied if refused.
func (p *ResolvedPolicy) RequireNetworkActivity(settings NetworkSettings, activity NetworkActivity) error {
	if !p.NetworkAllowed(settings, activity) {
		return fmt.Errorf("%w (%s)", ErrNetworkActivityDenied, activity)
	}
	return nil
}

// DocURL maps a repository doc path (docs/*.md, gui/docs/*.md, gui/devdocs/*.md) to its canonical rendered HTML URL.
func (p *ResolvedPolicy) DocURL(docPath, fragment string) string {
	rawPath, inlineFrag, hasHash := strings.Cut(docPath, "#")
	frag := fragment
	if frag == "" && hasHash {
		frag = inlineFrag
	}
	clean := strings.TrimSpace(rawPath)
	clean = strings.TrimPrefix(clean, "./")
	clean = strings.TrimPrefix(clean, "/")

	docs := p.NetworkLinks.Docs
	base := docs.CLIDocsBaseURL
	rel := clean
	switch {
	case strings.HasPrefix(clean, "gui/devdocs/"):
		base = docs.AppDevdocsBaseURL
		rel = strings.TrimPrefix(clean, "gui/devdocs/")
	case strings.HasPrefix(clean, "gui/docs/"):
		base = docs.AppDocsBaseURL
		rel = strings.TrimPrefix(clean, "gui/docs/")
	case strings.HasPrefix(clean, "docs/"):
		base = docs.CLIDocsBaseURL
		rel = strings.TrimPrefix(clean, "docs/")
	}

	var htmlRel string
	switch {
	case rel == "README.md":
		htmlRel = "index.html"
	case strings.HasSuffix(rel, ".md"):
		htmlRel = strings.TrimSuffix(rel, ".md") + ".html"
	case strings.HasSuffix(rel, ".html"):
		htmlRel = rel
	default:
		htmlRel = rel + ".html"
	}

	out := base + "/" + htmlRel
	if frag != "" {
		return out + "#" + frag
	}
	return out
}

// DiagnosticDocURL validates a public diagnostic troubleshooting link with a safe code fragment.
func (p *ResolvedPolicy) DiagnosticDocURL(raw string) (*url.URL, bool) {
	prefix := p.DocURL(p.NetworkLinks.Docs.DiagnosticDoc, "") + "#"
	if !strings.HasPrefix(raw, prefix) {
		return nil, false
	}
	fragment := strings.TrimPrefix(raw, prefix)
	if len(fragment) == 0 || len(fragment) > 100 || !diagnosticFragmentRe.MatchString(fragment) {
		return nil, false
	}
	parsed, err := url.Parse(prefix + fragment)
	if err != nil {
		return nil, false
	}
	return parsed, true
}

// LearnDocURL validates an exact public URL against network_links.learn_doc_allowlist.
func (p *ResolvedPolicy) LearnDocURL(raw string) (*url.URL, bool) {
	for _, allowed := range p.NetworkLinks.LearnDocAllowlist {
		if raw == allowed {
			parsed, err := url.Parse(allowed)
			if err != nil {
				return nil, false
			}
			return parsed, true
		}
	}
	return nil, false
}

// CertificationEvidenceURL returns the policy-backed certification anchor URL for a command path.
func (p *ResolvedPolicy) CertificationEvidenceURL(commandPath string) (*url.URL, bool) {
	trimmed := strings.TrimSpace(commandPath)
	if trimmed == "" {
		return nil, false
	}
	anchor := EncodeHaplogroup(strings.ReplaceAll(trimmed, " ", "-"))
	parsed, err := url.Parse(p.NetworkLinks.ExternalTools.CertificationBaseURL + "#command-" + anchor)
	if err != nil {
		return nil, false
	}
	return parsed, true
}

// GeneIobioBuild maps a local build key (e.g. "hg38") to the gene.iobio build name ("GRCh38").
func (p *ResolvedPolicy) GeneIobioBuild(build string) (string, bool) {
	mapped, ok := p.NetworkLinks.ExternalTools.GeneIobioBuilds[build]
	return mapped, ok
}

// GeneIobioURL constructs the external gene.iobio launch URL for a validated gene and build.
func (p *ResolvedPolicy) GeneIobioURL(gene, build string) (*url.URL, bool) {
	mappedBuild, ok := p.GeneIobioBuild(build)
	if !ok || strings.TrimSpace(gene) == "" {
		return nil, false
	}
	parsed, err := url.Parse(p.NetworkLinks.ExternalTools.GeneIobioURL)
	if err != nil {
		return nil, false
	}
	q := url.Values{}
	q.Set("gene", gene)
	q.Set("build", mappedBuild)
	parsed.RawQuery = q.Encode()
	return parsed, true
}

func isUnreservedRFC3986Byte(b byte) bool {
	return (b >= 'A' && b <= 'Z') ||
		(b >= 'a' && b <= 'z') ||
		(b >= '0' && b <= '9') ||
		b == '-' || b == '.' || b == '_' || b == '~'
}

// EncodeHaplogroup percent-encodes value per RFC 3986, matching Python urllib.parse.quote(value, safe="")
// and gui/app/shared/lineage-links.ts encodeHaplogroup.
func EncodeHaplogroup(value string) string {
	const hexDigits = "0123456789ABCDEF"
	var buf strings.Builder
	buf.Grow(len(value))
	for i := 0; i < len(value); i++ {
		b := value[i]
		if isUnreservedRFC3986Byte(b) {
			buf.WriteByte(b)
		} else {
			buf.WriteByte('%')
			buf.WriteByte(hexDigits[b>>4])
			buf.WriteByte(hexDigits[b&0x0F])
		}
	}
	return buf.String()
}

func hasControlOrInvalidUTF8(value string) bool {
	if !utf8.ValidString(value) {
		return true
	}
	for _, r := range value {
		if r <= 0x1F || r == 0x7F {
			return true
		}
	}
	return false
}

// NormalizeHaplogroup trims and validates a haplogroup label against central policy limits and unknown tokens.
func (p *ResolvedPolicy) NormalizeHaplogroup(raw string) (string, bool) {
	if hasControlOrInvalidUTF8(raw) {
		return "", false
	}
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" || utf8.RuneCountInString(trimmed) > p.NetworkLinks.LineageLinks.MaxHaplogroupLength {
		return "", false
	}
	lower := strings.ToLower(trimmed)
	for _, unknown := range p.NetworkLinks.LineageLinks.UnknownHaplogroups {
		if lower == strings.ToLower(unknown) {
			return "", false
		}
	}
	return trimmed, true
}

func (p *ResolvedPolicy) renderLineageLinks(ids []string, templates []LineageLinkTemplate, cleaned, encoded string) []LineageExternalLink {
	byID := make(map[string]LineageLinkTemplate, len(templates))
	for _, tpl := range templates {
		byID[tpl.ID] = tpl
	}
	out := make([]LineageExternalLink, 0, len(ids))
	for _, id := range ids {
		tpl, ok := byID[id]
		if !ok {
			continue
		}
		target := encoded
		if tpl.ID == "phylotree" {
			target = EncodeHaplogroup(phylotreeSubtreePage(cleaned))
		} else if tpl.ID == "isogg" {
			target = EncodeHaplogroup(isoggTopLevelPage(cleaned))
		}
		out = append(out, LineageExternalLink{
			ID:    tpl.ID,
			Label: tpl.Label,
			Href:  strings.ReplaceAll(tpl.URLTemplate, "{haplogroup}", target),
		})
	}
	return out
}

func matchesSubtreePrefix(hg, prefix string) bool {
	if !strings.HasPrefix(hg, prefix) {
		return false
	}
	if len(prefix) > 0 && prefix[len(prefix)-1] >= '0' && prefix[len(prefix)-1] <= '9' && len(hg) > len(prefix) {
		next := hg[len(prefix)]
		if next >= '0' && next <= '9' {
			return false
		}
	}
	return true
}

// isoggTopLevelPage maps a Y-DNA haplogroup to its top-level ISOGG tree page stem (A-T),
// matching Python core/lineage_links.py:isogg_top_level_page.
func isoggTopLevelPage(haplogroup string) string {
	hg := strings.ToUpper(strings.TrimSpace(haplogroup))
	if len(hg) > 0 && hg[0] >= 'A' && hg[0] <= 'T' {
		return "ISOGG_Hapgrp" + hg[:1]
	}
	return "index"
}

// phylotreeSubtreePage maps an mtDNA haplogroup to its PhyloTree Build 17 subtree page
// (matching Python core/lineage_links.py:phylotree_subtree_page).
func phylotreeSubtreePage(haplogroup string) string {
	hg := strings.ToUpper(strings.TrimSpace(haplogroup))
	if hg == "" {
		return "index"
	}
	if matchesSubtreePrefix(hg, "R0") || strings.HasPrefix(hg, "HV") || strings.HasPrefix(hg, "H") || strings.HasPrefix(hg, "V") {
		return "R0"
	}
	if strings.HasPrefix(hg, "JT") || strings.HasPrefix(hg, "J") || strings.HasPrefix(hg, "T") {
		return "JT"
	}
	if strings.HasPrefix(hg, "UK") || strings.HasPrefix(hg, "U") || strings.HasPrefix(hg, "K") {
		return "U"
	}
	for _, p := range []string{"L0", "L1", "L2", "L3", "L4", "L5", "L6"} {
		if matchesSubtreePrefix(hg, p) {
			return p
		}
	}
	if matchesSubtreePrefix(hg, "M7") {
		return "M7"
	}
	if matchesSubtreePrefix(hg, "M8") || strings.HasPrefix(hg, "CZ") || strings.HasPrefix(hg, "C") || strings.HasPrefix(hg, "Z") {
		return "M8"
	}
	if matchesSubtreePrefix(hg, "M9") || strings.HasPrefix(hg, "E") {
		return "M9"
	}
	if matchesSubtreePrefix(hg, "N1") || strings.HasPrefix(hg, "I") {
		return "N1"
	}
	if matchesSubtreePrefix(hg, "N2") || strings.HasPrefix(hg, "W") {
		return "N2"
	}
	if matchesSubtreePrefix(hg, "N9") || strings.HasPrefix(hg, "Y") {
		return "N9"
	}
	if matchesSubtreePrefix(hg, "R9") || strings.HasPrefix(hg, "F") {
		return "R9"
	}
	for _, p := range []string{"A", "B", "D", "G", "X"} {
		if strings.HasPrefix(hg, p) {
			return p
		}
	}
	if strings.HasPrefix(hg, "M") || strings.HasPrefix(hg, "Q") {
		return "M"
	}
	if strings.HasPrefix(hg, "N") || strings.HasPrefix(hg, "O") || strings.HasPrefix(hg, "S") {
		return "N"
	}
	if strings.HasPrefix(hg, "R") || strings.HasPrefix(hg, "P") {
		return "R"
	}
	return "index"
}

// LineageExternalLinks builds canonical PhyloTree, YFull, HRAS, mitoLEAF, and FTDNA links for a haplogroup,
// matching Python core/lineage_links.py and gui/app/shared/lineage-links.ts.
func (p *ResolvedPolicy) LineageExternalLinks(kind LineageKind, haplogroup string) []LineageExternalLink {
	cleaned, ok := p.NormalizeHaplogroup(haplogroup)
	if !ok {
		return nil
	}
	encoded := EncodeHaplogroup(cleaned)
	ll := p.NetworkLinks.LineageLinks
	if kind == LineageKindMt {
		return p.renderLineageLinks(ll.TreeLinkIDsMt["default"], ll.MtTemplates, cleaned, encoded)
	}
	return p.renderLineageLinks(ll.TreeLinkIDsY["default"], ll.YTemplates, cleaned, encoded)
}

// LineageExternalLinksForTree builds public tree links scoped to a specific calling tree_id.
func (p *ResolvedPolicy) LineageExternalLinksForTree(kind LineageKind, treeID, haplogroup string) []LineageExternalLink {
	cleaned, ok := p.NormalizeHaplogroup(haplogroup)
	if !ok {
		return nil
	}
	encoded := EncodeHaplogroup(cleaned)
	ll := p.NetworkLinks.LineageLinks
	if kind == LineageKindMt {
		ids, found := ll.TreeLinkIDsMt[treeID]
		if !found {
			if phylo, ok := ll.TreeLinkIDsMt["phylotree"]; ok {
				ids = phylo
			} else {
				ids = ll.TreeLinkIDsMt["default"]
			}
		}
		return p.renderLineageLinks(ids, ll.MtTemplates, cleaned, encoded)
	}
	ids, found := ll.TreeLinkIDsY[treeID]
	if !found {
		ids = ll.TreeLinkIDsY["default"]
	}
	return p.renderLineageLinks(ids, ll.YTemplates, cleaned, encoded)
}

// LineageLinkURL accepts only canonical policy-configured YFull, HRAS, or FTDNA haplogroup URLs.
func (p *ResolvedPolicy) LineageLinkURL(raw string) (*url.URL, bool) {
	parsed, err := url.Parse(raw)
	if err != nil {
		return nil, false
	}
	if parsed.Scheme != "https" ||
		parsed.User != nil ||
		parsed.Port() != "" ||
		parsed.Fragment != "" ||
		parsed.String() != raw {
		return nil, false
	}
	ll := p.NetworkLinks.LineageLinks
	allTemplates := make([]LineageLinkTemplate, 0, len(ll.YTemplates)+len(ll.MtTemplates))
	allTemplates = append(allTemplates, ll.YTemplates...)
	allTemplates = append(allTemplates, ll.MtTemplates...)

	for _, tpl := range allTemplates {
		prefix, suffix, ok := strings.Cut(tpl.URLTemplate, "{haplogroup}")
		if !ok {
			continue
		}
		if !strings.HasPrefix(raw, prefix) || !strings.HasSuffix(raw, suffix) {
			continue
		}
		if len(raw) <= len(prefix)+len(suffix) {
			continue
		}
		encoded := raw[len(prefix) : len(raw)-len(suffix)]
		decoded, err := url.PathUnescape(encoded)
		if err != nil {
			continue
		}
		normalized, ok := p.NormalizeHaplogroup(decoded)
		if !ok {
			continue
		}
		canonical := EncodeHaplogroup(normalized)
		if canonical != encoded {
			continue
		}
		canonicalURL, err := url.Parse(prefix + canonical + suffix)
		if err != nil {
			continue
		}
		return canonicalURL, true
	}
	return nil, false
}

// AllowedExternalURL accepts any policy-approved diagnostic doc, Learn doc, or lineage external URL.
func (p *ResolvedPolicy) AllowedExternalURL(raw string) (*url.URL, bool) {
	if u, ok := p.DiagnosticDocURL(raw); ok {
		return u, true
	}
	if u, ok := p.LearnDocURL(raw); ok {
		return u, true
	}
	return p.LineageLinkURL(raw)
}
