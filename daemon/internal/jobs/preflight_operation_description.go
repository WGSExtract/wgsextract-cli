package jobs

import (
	"bytes"
	"encoding/json"
	"fmt"
)

// parseOperationDescription checks the closed transport envelope. Params remains
// an open object: its contents are the operation's own parameter schema.
func parseOperationDescription(raw []byte) (*OperationDescription, error) {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil || fields == nil {
		return nil, fmt.Errorf("operation description must be an object")
	}
	for key := range fields {
		switch key {
		case "op", "kind", "summary", "certification", "command", "params", "destructive", "destructive_allowed":
		default:
			return nil, fmt.Errorf("unknown operation description field %q", key)
		}
	}
	for _, key := range []string{"op", "kind", "summary", "certification", "command", "params"} {
		if _, present := fields[key]; !present {
			return nil, fmt.Errorf("missing operation description field %q", key)
		}
	}
	for _, key := range []string{"op", "kind", "summary", "certification", "command"} {
		var value string
		if bytes.Equal(bytes.TrimSpace(fields[key]), []byte("null")) || json.Unmarshal(fields[key], &value) != nil {
			return nil, fmt.Errorf("operation description field %q must be a string", key)
		}
	}
	for _, key := range []string{"destructive", "destructive_allowed"} {
		if value, present := fields[key]; present {
			var flag bool
			if bytes.Equal(bytes.TrimSpace(value), []byte("null")) || json.Unmarshal(value, &flag) != nil {
				return nil, fmt.Errorf("operation description field %q must be a boolean", key)
			}
		}
	}
	var out OperationDescription
	canonical, err := json.Marshal(fields)
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(canonical, &out); err != nil {
		return nil, err
	}
	if out.Params == nil {
		return nil, fmt.Errorf("operation description params must be an object")
	}
	if out.Kind != KindQuery && out.Kind != KindJob {
		return nil, fmt.Errorf("invalid operation description kind %q", out.Kind)
	}
	switch out.Certification {
	case "Certified", "Validated", "Tested", "Experimental":
	default:
		return nil, fmt.Errorf("invalid operation description certification %q", out.Certification)
	}
	return &out, nil
}
