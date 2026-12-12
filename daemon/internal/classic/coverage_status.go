package classic

import "strconv"

// CoverageStatusValues maps `wgsextract --json info calculate-coverage --status`
// to `{ values: { coverage_done: "true" | "false" } }`, matching
// gui/examples/WGSExtract/transforms/coverage-status.mjs.
func CoverageStatusValues(doc map[string]any) (map[string]any, error) {
	current := false
	if details := asMap(doc["details"]); details != nil {
		if v, ok := details["current"].(bool); ok && v {
			current = true
		}
	}
	return map[string]any{
		"values": map[string]any{
			"coverage_done": strconv.FormatBool(current),
		},
	}, nil
}
