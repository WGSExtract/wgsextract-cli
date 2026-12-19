package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestCapabilitiesResponseJSON(t *testing.T) {
	for _, raw := range []string{
		`{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":null}`,
		`{"architecture":"","gpu":"","logical_cpus":0,"memory_bytes":0}`,
		`{"architecture":"arm64","gpu":"NVIDIA","logical_cpus":8,"memory_bytes":17179869184}`,
		`{"architecture":"x86_64","gpu":null,"logical_cpus":-0,"memory_bytes":1e+30}`,
		`{"architecture":null,"gpu":null,"logical_cpus":-4,"memory_bytes":9007199254740992}`,
	} {
		t.Run(raw, func(t *testing.T) {
			response, err := parseCapabilitiesResponse([]byte(raw))
			if err != nil {
				t.Fatal(err)
			}
			var old map[string]any
			if err := json.Unmarshal([]byte(raw), &old); err != nil {
				t.Fatal(err)
			}
			for name, value := range map[string]any{"map": old, "generated": response} {
				encoded, err := json.Marshal(value)
				if err != nil || string(encoded) != raw {
					t.Fatalf("%s JSON = %s, err = %v; want %s", name, encoded, err, raw)
				}
			}
		})
	}
}

func TestCapabilitiesResponseRejectsNonSchemaShapes(t *testing.T) {
	valid := map[string]any{"architecture": "arm64", "gpu": nil, "logical_cpus": float64(8), "memory_bytes": nil}
	cases := map[string]string{
		"empty":      `{}`,
		"only extra": `{"extra":"worker"}`,
		"null":       `null`,
		"array":      `[]`,
		"scalar":     `true`,
		"malformed":  `{`,
	}
	for key := range valid {
		missing := map[string]any{}
		for field, value := range valid {
			if field != key {
				missing[field] = value
			}
		}
		encoded, err := json.Marshal(missing)
		if err != nil {
			t.Fatal(err)
		}
		cases["missing "+key] = string(encoded)
		for _, wrong := range []any{true, []any{}, map[string]any{}} {
			bad := map[string]any{}
			for field, value := range valid {
				bad[field] = value
			}
			bad[key] = wrong
			encoded, err := json.Marshal(bad)
			if err != nil {
				t.Fatal(err)
			}
			cases[fmt.Sprintf("wrong %s %T", key, wrong)] = string(encoded)
		}
	}
	cases["extra key"] = `{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":null,"extra":"worker"}`
	cases["numeric architecture"] = `{"architecture":1,"gpu":null,"logical_cpus":null,"memory_bytes":null}`
	cases["numeric gpu"] = `{"architecture":null,"gpu":1,"logical_cpus":null,"memory_bytes":null}`
	cases["string cpus"] = `{"architecture":null,"gpu":null,"logical_cpus":"unknown","memory_bytes":null}`
	cases["string memory"] = `{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":"unknown"}`
	cases["fractional cpus"] = `{"architecture":null,"gpu":null,"logical_cpus":1.5,"memory_bytes":null}`
	cases["fraction underflow"] = `{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":1e-1000000000}`
	cases["fraction rounded by float64"] = `{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":9007199254740992.1}`
	cases["fractional memory"] = `{"architecture":null,"gpu":null,"logical_cpus":null,"memory_bytes":1.5}`
	for name, raw := range cases {
		t.Run(name, func(t *testing.T) {
			response, err := parseCapabilitiesResponse([]byte(raw))
			var requestErr *RequestError
			if response != nil || !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" {
				t.Fatalf("response = %+v, error = %v; want internal 500", response, err)
			}
		})
	}
}

func TestCapabilitiesInvalidResponseIsNotCached(t *testing.T) {
	responsePath := filepath.Join(t.TempDir(), "response.json")
	if err := os.WriteFile(responsePath, []byte(`{}`), 0o600); err != nil {
		t.Fatal(err)
	}
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
with open(sys.argv[1], encoding="utf-8") as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath, responsePath}, Env: os.Environ(), Timeout: 10 * time.Second}
	defer eval.Close()
	if _, err := eval.Capabilities(context.Background(), PreflightContext{}); err == nil {
		t.Fatal("expected invalid response error")
	}
	if err := os.WriteFile(responsePath, []byte(`{"architecture":"arm64","gpu":null,"logical_cpus":8,"memory_bytes":null}`), 0o600); err != nil {
		t.Fatal(err)
	}
	response, err := eval.Capabilities(context.Background(), PreflightContext{})
	if err != nil || response == nil || response.Architecture == nil || *response.Architecture != "arm64" {
		t.Fatalf("retry response = %+v, error = %v", response, err)
	}
}
