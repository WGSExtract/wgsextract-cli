package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"
)

func TestDiskEstimateResponseJSON(t *testing.T) {
	for _, raw := range []string{
		`{"available_bytes":null,"components":{},"estimated_bytes":null,"paths":[]}`,
		`{"available_bytes":-0,"components":{"future":-1,"output":9007199254740992,"scratch":1e+30,"zero":-0},"estimated_bytes":1e+30,"paths":["a\\b","\u003csample\u003e",""]}`,
	} {
		t.Run(raw, func(t *testing.T) {
			response, err := parseDiskEstimateResponse([]byte(raw))
			if err != nil {
				t.Fatal(err)
			}
			var old map[string]any
			if err := json.Unmarshal([]byte(raw), &old); err != nil {
				t.Fatal(err)
			}
			want, err := json.Marshal(old)
			if err != nil || string(want) != raw {
				t.Fatalf("old=%s literal=%s err=%v", want, raw, err)
			}
			got, err := json.Marshal(response)
			if err != nil || string(got) != raw {
				t.Fatalf("generated=%s literal=%s err=%v", got, raw, err)
			}
		})
	}
	got, err := json.Marshal(DiskEstimate{})
	if err != nil || string(got) != `{"available_bytes":null,"components":null,"estimated_bytes":null,"paths":null}` {
		t.Fatalf("zero=%s err=%v", got, err)
	}
}

func TestDiskEstimateResponseRejectsNonSchemaShapes(t *testing.T) {
	valid := map[string]any{"available_bytes": 0, "components": map[string]any{}, "estimated_bytes": 0, "paths": []string{}}
	cases := map[string]string{"null": `null`, "empty": `{}`, "array": `[]`, "scalar": `true`, "malformed": `{`, "unknown": `{"available_bytes":null,"components":{},"estimated_bytes":null,"paths":[],"extra":true}`}
	for key := range valid {
		missing := map[string]any{}
		for field, value := range valid {
			if field != key {
				missing[field] = value
			}
		}
		raw, err := json.Marshal(missing)
		if err != nil {
			t.Fatal(err)
		}
		cases["missing "+key] = string(raw)
		for _, wrong := range []any{true, "bad", []any{}, map[string]any{}, nil} {
			if (key == "available_bytes" || key == "estimated_bytes") && wrong == nil {
				continue
			}
			if key == "components" {
				if _, ok := wrong.(map[string]any); ok {
					continue
				}
			}
			if key == "paths" {
				if _, ok := wrong.([]any); ok {
					continue
				}
			}
			bad := map[string]any{}
			for field, value := range valid {
				bad[field] = value
			}
			bad[key] = wrong
			raw, err := json.Marshal(bad)
			if err != nil {
				t.Fatal(err)
			}
			cases[fmt.Sprintf("wrong %s %T", key, wrong)] = string(raw)
		}
	}
	cases["null path"] = `{"available_bytes":null,"components":{},"estimated_bytes":null,"paths":[null]}`
	for _, value := range []string{"1.5", "9007199254740992.1", "1e-1000000000", "1e309", "null", "true", `"1"`} {
		cases["component "+value] = fmt.Sprintf(`{"available_bytes":null,"components":{"future":%s},"estimated_bytes":null,"paths":[]}`, value)
		if value != "null" {
			for _, key := range []string{"available_bytes", "estimated_bytes"} {
				cases[key+value] = fmt.Sprintf(`{"available_bytes":0,"components":{},"estimated_bytes":0,"paths":[],"%s":%s}`, key, value)
			}
		}
	}
	for name, raw := range cases {
		t.Run(name, func(t *testing.T) {
			out, err := parseDiskEstimateResponse([]byte(raw))
			var requestErr *RequestError
			if out != nil || !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" {
				t.Fatalf("out=%+v err=%v", out, err)
			}
		})
	}
}

func TestDiskEstimateResponseDuplicateKeysUseLastValue(t *testing.T) {
	raw := `{"available_bytes":null,"components":{"invalid":true},"components":{"kept":0},"estimated_bytes":null,"paths":[]}`
	out, err := parseDiskEstimateResponse([]byte(raw))
	if err != nil || !reflect.DeepEqual(out.Components, map[string]float64{"kept": 0}) {
		t.Fatalf("out=%+v err=%v", out, err)
	}
}

func TestAlternateOutputResponseValidatesReturnedDiskArray(t *testing.T) {
	for name, raw := range map[string]string{
		"duplicate estimate":   `{"check":true,"estimate":{"disk":[{}]},"estimate":{}}`,
		"mixed-case estimate":  `{"check":true,"estimate":{},"Estimate":{"disk":[{}]}}`,
		"capitalized estimate": `{"check":true,"Estimate":{"disk":[{}]}}`,
		"invalid later member": `{"check":true,"Estimate":{"disk":[{"available_bytes":null,"components":{},"estimated_bytes":null,"paths":[]},{}]}}`,
	} {
		t.Run(name, func(t *testing.T) {
			out, err := parseAlternateOutputResponse([]byte(raw))
			var requestErr *RequestError
			if out != nil || !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" || requestErr.Message != "Invalid disk estimate response from preflight." {
				t.Fatalf("out=%+v err=%v", out, err)
			}
		})
	}
}

func TestAlternateOutputResponsePreservesEstimateMerging(t *testing.T) {
	validDisk := `[{"available_bytes":null,"components":{},"estimated_bytes":null,"paths":[]}]`
	for name, raw := range map[string]string{
		"duplicate estimate":   `{"check":true,"estimate":{"disk":` + validDisk + `},"estimate":{"extra":true}}`,
		"mixed-case estimate":  `{"check":true,"estimate":{"disk":` + validDisk + `},"Estimate":{"extra":true}}`,
		"capitalized estimate": `{"check":true,"Estimate":{"disk":` + validDisk + `,"extra":true}}`,
		"replaced disk":        `{"check":true,"estimate":{"disk":[{}]},"Estimate":{"disk":` + validDisk + `,"extra":true}}`,
		"reset estimate":       `{"check":true,"estimate":{"disk":[{}]},"Estimate":null,"estimate":{"disk":` + validDisk + `,"extra":true}}`,
	} {
		t.Run(name, func(t *testing.T) {
			out, err := parseAlternateOutputResponse([]byte(raw))
			if err != nil {
				t.Fatal(err)
			}
			if !out.Check || out.Estimate["extra"] != true {
				t.Fatalf("out=%+v", out)
			}
			disks, ok := out.Estimate["disk"].([]DiskEstimate)
			if !ok || len(disks) != 1 || disks[0].Paths == nil || len(disks[0].Paths) != 0 || disks[0].Components == nil || len(disks[0].Components) != 0 || disks[0].AvailableBytes != nil || disks[0].EstimatedBytes != nil {
				t.Fatalf("disk=%+v", out.Estimate["disk"])
			}
		})
	}
}

func TestDiskEstimateBridges(t *testing.T) {
	path := filepath.Join(t.TempDir(), "response.json")
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
with open(sys.argv[1], encoding="utf-8") as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath, path}, Env: os.Environ(), Timeout: 10 * time.Second}
	defer eval.Close()
	for _, alternate := range []bool{false, true} {
		for _, raw := range []string{`{}`, `{"disk":null}`, `{"disk":true,"extra":{"preserved":true}}`, `{"disk":[]}`, `{"disk":[{"available_bytes":null,"components":{"future":0},"estimated_bytes":null,"paths":[]}]}`, `{"disk":[{}]}`} {
			t.Run(fmt.Sprintf("alternate=%t/%s", alternate, raw), func(t *testing.T) {
				body := raw
				if alternate {
					body = `{"check":true,"estimate":` + raw + `}`
				}
				if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
					t.Fatal(err)
				}
				var got map[string]any
				var err error
				if alternate {
					var out *AlternateOutputResult
					out, err = eval.PrepareAlternateOutput(context.Background(), AlternateOutputRequest{Check: true})
					if out != nil {
						got = out.Estimate
					}
				} else {
					got, err = eval.Estimate(context.Background(), EstimateRequest{})
				}
				if raw == `{"disk":[{}]}` {
					var requestErr *RequestError
					if got != nil || !errors.As(err, &requestErr) || requestErr.Code != "internal" {
						t.Fatalf("got=%v err=%v", got, err)
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				encoded, err := json.Marshal(got)
				if err != nil || string(encoded) != raw {
					t.Fatalf("got=%s want=%s err=%v", encoded, raw, err)
				}
				if _, ok := got["disk"].([]DiskEstimate); (raw == `{"disk":[]}` || raw == `{"disk":[{"available_bytes":null,"components":{"future":0},"estimated_bytes":null,"paths":[]}]}`) && !ok {
					t.Fatalf("not generated: %T", got["disk"])
				}
			})
		}
	}
}
