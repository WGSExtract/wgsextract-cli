package classic

import "strings"

// Provenance describes the source, organization, and license metadata shown in
// Classic UI row tooltips across Reference Data, Reference Genomes, and Tools tables.
type Provenance struct {
	Summary      string `json:"summary"`
	Source       string `json:"source"`
	Organization string `json:"organization"`
	License      string `json:"license"`
}

// ExtraField is an optional labeled metadata line appended to a provenance tooltip.
type ExtraField struct {
	Label string
	Value string
}

// FormatProvenanceTooltip formats a multi-line tooltip matching
// gui/examples/WGSExtract/transforms/tooltip-format.mjs.
func FormatProvenanceTooltip(meta Provenance, extras ...ExtraField) string {
	lines := make([]string, 0, 4+len(extras))
	if meta.Summary != "" {
		lines = append(lines, meta.Summary)
	}
	if meta.Source != "" {
		lines = append(lines, "Source: "+meta.Source)
	}
	if meta.Organization != "" {
		lines = append(lines, "Organization: "+meta.Organization)
	}
	if meta.License != "" {
		lines = append(lines, "License: "+meta.License)
	}
	for _, extra := range extras {
		if extra.Value != "" {
			lines = append(lines, extra.Label+": "+extra.Value)
		}
	}
	return strings.Join(lines, "\n")
}
