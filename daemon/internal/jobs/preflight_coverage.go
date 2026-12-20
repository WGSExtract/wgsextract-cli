package jobs

import (
	"bytes"
	"encoding/json"
	"fmt"
)

// parseCoverageOutcome validates the interactive Python reply, not the native
// per-file enrichment hot path. All six coverage response definitions are closed.
func parseCoverageOutcome(raw []byte) (*CoverageOutcome, error) {
	if err := validateCoverageObject(raw, "CoverageOutcome"); err != nil {
		return nil, err
	}
	// Decode each validated final field separately. Unmarshalling the whole
	// object into a struct would merge duplicate summary objects into its map.
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	var out CoverageOutcome
	for key, target := range map[string]any{
		"summary": &out.Summary, "bands": &out.Bands, "bands_unavailable": &out.BandsUnavailable,
	} {
		if value, exists := fields[key]; exists {
			if err := json.Unmarshal(value, target); err != nil {
				return nil, err
			}
		}
	}
	return &out, nil
}

func validateCoverageObject(raw json.RawMessage, definition string) error {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
		return fmt.Errorf("%s must be an object", definition)
	}
	// Keep the outcome's established last-summary-wins behavior, but reject
	// duplicate nested keys rather than returning an ambiguously validated object.
	if definition != "CoverageOutcome" {
		decoder := json.NewDecoder(bytes.NewReader(raw))
		if _, err := decoder.Token(); err != nil {
			return err
		}
		seen := make(map[string]bool, len(fields))
		for decoder.More() {
			token, err := decoder.Token()
			if err != nil {
				return err
			}
			key := token.(string)
			if seen[key] {
				return fmt.Errorf("%s duplicate field %s", definition, key)
			}
			seen[key] = true
			var value json.RawMessage
			if err := decoder.Decode(&value); err != nil {
				return err
			}
		}
	}
	var required []string
	var properties map[string]string
	switch definition {
	case "CoverageOutcome":
		required = []string{"summary"}
		properties = map[string]string{"summary": "CoverageSummary", "bands": "CoverageBands", "bands_unavailable": "boolean"}
	case "CoverageBands":
		required = []string{"n_gaps_excluded", "rows"}
		properties = map[string]string{"n_gaps_excluded": "boolean", "rows": "[]CoverageBandRow"}
	case "CoverageBandRow":
		required = []string{"name", "fractions"}
		properties = map[string]string{"name": "string", "fractions": "[]number"}
	case "CoverageSummary":
		required = []string{"job_id", "scope", "sampled", "chromosomes"}
		properties = map[string]string{
			"job_id": "string", "scope": "scope", "sampled": "boolean", "chromosomes": "[]CoverageChromosome",
			"region": "string", "depth_method": "depth_method", "breadth_method": "breadth_method",
			"n_gaps_excluded": "boolean", "mean_depth": "number", "mapped_pct": "number", "read_length": "number",
			"paired": "boolean", "sex_evidence": "LibrarySex",
		}
	case "CoverageChromosome":
		required = []string{"name"}
		properties = map[string]string{"name": "string", "depth": "number", "breadth_pct": "number"}
	case "LibrarySex":
		required = []string{"value", "method", "confidence", "declared"}
		properties = map[string]string{"value": "string", "method": "string", "confidence": "confidence", "declared": "boolean"}
	default:
		return fmt.Errorf("unknown coverage definition %s", definition)
	}
	for _, key := range required {
		if _, exists := fields[key]; !exists {
			return fmt.Errorf("%s missing %s", definition, key)
		}
	}
	for key, value := range fields {
		typ, known := properties[key]
		if !known {
			return fmt.Errorf("%s unknown field %s", definition, key)
		}
		if err := validateCoverageValue(value, typ); err != nil {
			return fmt.Errorf("%s.%s: %w", definition, key, err)
		}
	}
	return nil
}

func validateCoverageValue(raw json.RawMessage, typ string) error {
	var value any
	if err := json.Unmarshal(raw, &value); err != nil {
		return err
	}
	valid := false
	switch typ {
	case "string":
		_, valid = value.(string)
	case "boolean":
		_, valid = value.(bool)
	case "number":
		_, valid = value.(float64)
	case "scope", "depth_method", "breadth_method", "confidence":
		text, ok := value.(string)
		if ok {
			switch typ {
			case "scope":
				valid = text == "whole_file" || text == "region" || text == "targets"
			case "depth_method":
				valid = text == "read_counts" || text == "sampled_windows"
			case "breadth_method":
				valid = text == "exact" || text == "sampled_windows"
			case "confidence":
				valid = text == "high" || text == "medium" || text == "low"
			}
		}
	case "[]CoverageBandRow", "[]CoverageChromosome", "[]number":
		var rows []json.RawMessage
		if err := json.Unmarshal(raw, &rows); err != nil || rows == nil {
			break
		}
		for _, row := range rows {
			if err := validateCoverageValue(row, typ[2:]); err != nil {
				return err
			}
		}
		valid = true
	default:
		return validateCoverageObject(raw, typ)
	}
	if !valid {
		return fmt.Errorf("expected %s", typ)
	}
	return nil
}
