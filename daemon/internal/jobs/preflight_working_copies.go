package jobs

import (
	"encoding/json"
	"math/big"
	"net/http"
	"strings"
)

// workingCopyFields enforces required presence and non-null values in the closed
// working-copy definitions; decoding into a struct alone would lose these checks.
func workingCopyFields(raw []byte, keys ...string) (map[string]json.RawMessage, bool) {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil || len(fields) != len(keys) {
		return nil, false
	}
	for _, key := range keys {
		value, exists := fields[key]
		if !exists || string(value) == "null" {
			return nil, false
		}
	}
	return fields, true
}

func parseWorkingCopiesResponse(raw []byte) (*WorkingCopies, error) {
	invalid := func() (*WorkingCopies, error) {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid working-copies response from preflight."}
	}
	fields, ok := workingCopyFields(raw, "mode", "idle_hours", "max_size_gib", "copies")
	if !ok {
		return invalid()
	}
	var out WorkingCopies
	if json.Unmarshal(raw, &out) != nil {
		return invalid()
	}
	var rows []json.RawMessage
	if json.Unmarshal(fields["copies"], &rows) != nil {
		return invalid()
	}
	for _, row := range rows {
		copyFields, ok := workingCopyFields(row, "bytes", "id", "in_use", "last_used", "source")
		if !ok {
			return invalid()
		}
		// Keep float64 wire bytes from the former map decoder, but check the
		// original number exactly: rounding and underflow cannot make a fraction
		// a schema integer. Avoid huge rational exponents for underflowing values.
		var number float64
		value := copyFields["bytes"]
		if json.Unmarshal(value, &number) != nil {
			return invalid()
		}
		if number == 0 {
			mantissa := strings.SplitN(strings.ToLower(string(value)), "e", 2)[0]
			if strings.Trim(mantissa, "-0.") != "" {
				return invalid()
			}
		} else if exact, ok := new(big.Rat).SetString(string(value)); !ok || !exact.IsInt() {
			return invalid()
		}
	}
	return &out, nil
}

func parseWorkingCopyRemovedResponse(raw []byte) (*WorkingCopyRemoved, error) {
	_, ok := workingCopyFields(raw, "removed")
	var out WorkingCopyRemoved
	if !ok || json.Unmarshal(raw, &out) != nil {
		return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid working-copy removal response from preflight."}
	}
	return &out, nil
}
