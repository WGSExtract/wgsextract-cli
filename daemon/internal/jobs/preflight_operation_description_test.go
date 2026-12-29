package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"testing"
	"time"
)

func TestOperationDescriptionPreservesMapJSONBytes(t *testing.T) {
	for _, snapshot := range []string{
		`{"certification":"Tested","command":"","kind":"query","op":"","params":{},"summary":""}`,
		`{"certification":"Certified","command":"remove","destructive":false,"destructive_allowed":false,"kind":"job","op":"reads/remove-source","params":{"default":null,"nested":{"z":[false,-0,9007199254740992,"\u003cλ\u003e"]}},"summary":"Remove"}`,
		`{"certification":"Validated","command":"inspect","destructive":true,"destructive_allowed":true,"kind":"query","op":"inspect","params":{"type":"object"},"summary":"Inspect"}`,
		`{"certification":"Experimental","command":"inspect","destructive_allowed":false,"kind":"job","op":"inspect","params":{},"summary":"Inspect"}`,
	} {
		t.Run(snapshot, func(t *testing.T) {
			var old map[string]any
			if err := json.Unmarshal([]byte(snapshot), &old); err != nil {
				t.Fatal(err)
			}
			model, err := parseOperationDescription([]byte(snapshot))
			if err != nil {
				t.Fatal(err)
			}
			for name, value := range map[string]any{"old map": old, "generated model": model} {
				encoded, err := json.Marshal(value)
				if err != nil || string(encoded) != snapshot {
					t.Fatalf("%s bytes = %s, error = %v; want %s", name, encoded, err, snapshot)
				}
			}
		})
	}
}

func TestOperationDescriptionRejectsInvalidShapes(t *testing.T) {
	valid := `{"op":"inspect","kind":"query","summary":"","certification":"Tested","command":"inspect","params":{}}`
	for _, raw := range []string{`null`, `[]`, `{}`, `false`, `{"op":`, valid + `{}`} {
		if _, err := parseOperationDescription([]byte(raw)); err == nil {
			t.Errorf("accepted invalid document %s", raw)
		}
	}
	var base map[string]json.RawMessage
	if err := json.Unmarshal([]byte(valid), &base); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"op", "kind", "summary", "certification", "command", "params", "destructive", "destructive_allowed", "extra"} {
		values := []string{`null`, `[]`, `1`, `"wrong"`, `{}`, `false`}
		if key == "op" || key == "summary" || key == "command" {
			values = []string{`null`, `[]`, `1`, `{}`, `false`}
		}
		if key == "params" {
			values = []string{`null`, `[]`, `1`, `"wrong"`, `false`}
		}
		if key == "destructive" || key == "destructive_allowed" {
			values = []string{`null`, `[]`, `1`, `"wrong"`, `{}`}
		}
		for _, value := range values {
			t.Run(key+"="+value, func(t *testing.T) {
				fields := make(map[string]json.RawMessage, len(base)+1)
				for k, v := range base {
					fields[k] = v
				}
				fields[key] = json.RawMessage(value)
				raw, err := json.Marshal(fields)
				if err != nil {
					t.Fatal(err)
				}
				if _, err := parseOperationDescription(raw); err == nil {
					t.Fatalf("accepted invalid field: %s", raw)
				}
			})
		}
	}
	for key := range base {
		t.Run("missing "+key, func(t *testing.T) {
			fields := make(map[string]json.RawMessage, len(base)-1)
			for k, v := range base {
				if k != key {
					fields[k] = v
				}
			}
			raw, err := json.Marshal(fields)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := parseOperationDescription(raw); err == nil {
				t.Fatalf("accepted missing required key %q", key)
			}
		})
	}
}

func TestDescribeOperationRejectsInvalidBridgeResponse(t *testing.T) {
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
print(json.dumps({"ok": True, "data": {"op": False}}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath}, Timeout: 10 * time.Second}
	defer eval.Close()
	_, err := eval.DescribeOperation(context.Background(), "inspect", PreflightContext{})
	var requestError *RequestError
	if !errors.As(err, &requestError) || requestError.Status != http.StatusInternalServerError || requestError.Code != "internal" {
		t.Fatalf("invalid bridge response error = %v", err)
	}
}

func TestOperationDescriptionDuplicateParamsLastWins(t *testing.T) {
	raw := []byte(`{"op":"inspect","kind":"query","summary":"","certification":"Tested","command":"inspect","params":{"stale":true},"params":{"current":true}}`)
	got, err := parseOperationDescription(raw)
	if err != nil {
		t.Fatal(err)
	}
	if _, stale := got.Params["stale"]; stale {
		t.Fatalf("earlier params resurrected: %+v", got.Params)
	}
}
