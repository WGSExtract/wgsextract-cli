package jobs

import (
	"encoding/json"
	"math/big"
	"net/http"
	"strings"
)

// parseDiskEstimateResponse closes only the disk envelope. Component names remain
// dynamic; integer costs retain the former map decoder's float64 wire bytes.
func parseDiskEstimateResponse(raw []byte) (*DiskEstimate, error) {
	invalid := func() (*DiskEstimate, error) {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid disk estimate response from preflight."}
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil || len(fields) != 4 {
		return invalid()
	}
	for _, key := range []string{"available_bytes", "components", "estimated_bytes", "paths"} {
		if _, exists := fields[key]; !exists {
			return invalid()
		}
	}
	out := &DiskEstimate{}
	// Decode the last raw value of each field separately: struct map reuse must
	// not retain entries from an earlier duplicate components object.
	if string(fields["paths"]) == "null" || json.Unmarshal(fields["paths"], &out.Paths) != nil {
		return invalid()
	}
	var paths []json.RawMessage
	if json.Unmarshal(fields["paths"], &paths) != nil {
		return invalid()
	}
	for _, path := range paths {
		if string(path) == "null" {
			return invalid()
		}
	}
	for key, target := range map[string]**float64{"available_bytes": &out.AvailableBytes, "estimated_bytes": &out.EstimatedBytes} {
		if string(fields[key]) != "null" {
			number, ok := diskEstimateInteger(fields[key])
			if !ok {
				return invalid()
			}
			*target = &number
		}
	}
	var components map[string]json.RawMessage
	if json.Unmarshal(fields["components"], &components) != nil || components == nil {
		return invalid()
	}
	out.Components = make(map[string]float64, len(components))
	for key, value := range components {
		number, ok := diskEstimateInteger(value)
		if !ok {
			return invalid()
		}
		out.Components[key] = number
	}
	return out, nil
}

func diskEstimateInteger(raw json.RawMessage) (float64, bool) {
	var number float64
	if string(raw) == "null" || json.Unmarshal(raw, &number) != nil {
		return 0, false
	}
	if !strings.ContainsAny(string(raw), ".eE") {
		return number, true
	}
	if number == 0 {
		// Nonzero fractions can underflow; avoid constructing enormous rationals.
		mantissa := strings.SplitN(strings.ToLower(string(raw)), "e", 2)[0]
		return number, strings.Trim(mantissa, "-0.") == ""
	}
	exact, ok := new(big.Rat).SetString(string(raw))
	return number, ok && exact.IsInt()
}

// decodeEstimateDisks leaves the unapproved Estimate envelope map-backed. Only
// array members are DiskEstimate boundaries; absent, null and non-array disk
// values retain their old acceptance until the separate envelope decision.
func decodeEstimateDisks(raw []byte, out map[string]any) error {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return err
	}
	return decodeEstimateDiskValue(fields["disk"], out)
}

func decodeEstimateDiskValue(value json.RawMessage, out map[string]any) error {
	if len(value) == 0 || value[0] != '[' {
		return nil
	}
	var rows []json.RawMessage
	if err := json.Unmarshal(value, &rows); err != nil {
		return err
	}
	disks := make([]DiskEstimate, 0, len(rows))
	for _, row := range rows {
		disk, err := parseDiskEstimateResponse(row)
		if err != nil {
			return err
		}
		disks = append(disks, *disk)
	}
	out["disk"] = disks
	return nil
}
