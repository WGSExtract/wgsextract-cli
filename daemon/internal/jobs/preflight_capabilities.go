package jobs

import (
	"encoding/json"
	"math/big"
	"net/http"
	"strings"
)

// parseCapabilitiesResponse accepts exactly the public Capabilities schema.
// Numbers retain the old map decoder's float64 representation so large integers
// and negative zero keep their JSON bytes instead of narrowing to a Go integer.
func parseCapabilitiesResponse(raw []byte) (*Capabilities, error) {
	invalid := func() (*Capabilities, error) {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid capabilities response from preflight."}
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil || len(fields) != 4 {
		return invalid()
	}
	out := &Capabilities{}
	for key, target := range map[string]**string{"architecture": &out.Architecture, "gpu": &out.Gpu} {
		value, exists := fields[key]
		if !exists {
			return invalid()
		}
		if string(value) != "null" {
			var text string
			if err := json.Unmarshal(value, &text); err != nil {
				return invalid()
			}
			*target = &text
		}
	}
	for key, target := range map[string]**float64{"logical_cpus": &out.LogicalCpus, "memory_bytes": &out.MemoryBytes} {
		value, exists := fields[key]
		if !exists {
			return invalid()
		}
		if string(value) != "null" {
			var number float64
			if err := json.Unmarshal(value, &number); err != nil {
				return invalid()
			}
			if number == 0 {
				// A nonzero fraction can underflow float64; it is not an integer.
				mantissa := strings.SplitN(strings.ToLower(string(value)), "e", 2)[0]
				if strings.Trim(mantissa, "-0.") != "" {
					return invalid()
				}
			} else if exact, ok := new(big.Rat).SetString(string(value)); !ok || !exact.IsInt() {
				return invalid()
			}
			*target = &number
		}
	}
	return out, nil
}

func cloneCapabilities(value *Capabilities) *Capabilities {
	if value == nil {
		return nil
	}
	out := *value
	if value.Architecture != nil {
		text := *value.Architecture
		out.Architecture = &text
	}
	if value.Gpu != nil {
		text := *value.Gpu
		out.Gpu = &text
	}
	if value.LogicalCpus != nil {
		number := *value.LogicalCpus
		out.LogicalCpus = &number
	}
	if value.MemoryBytes != nil {
		number := *value.MemoryBytes
		out.MemoryBytes = &number
	}
	return &out
}
