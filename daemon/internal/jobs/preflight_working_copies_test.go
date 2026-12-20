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

func TestWorkingCopiesResponseJSON(t *testing.T) {
	for _, raw := range []string{
		`{"copies":[],"idle_hours":0,"max_size_gib":0,"mode":""}`,
		`{"copies":[{"bytes":4096,"id":"b","in_use":true,"last_used":1.25,"source":"a\\b"},{"bytes":-0,"id":"a","in_use":false,"last_used":-0,"source":"\u003csample\u003e"}],"idle_hours":1.5,"max_size_gib":2.25,"mode":"auto"}`,
		`{"copies":[{"bytes":1e+30,"id":"wide","in_use":false,"last_used":0,"source":""},{"bytes":9007199254740992,"id":"large","in_use":false,"last_used":2,"source":""}],"idle_hours":-0,"max_size_gib":-1,"mode":"future"}`,
	} {
		t.Run(raw, func(t *testing.T) {
			response, err := parseWorkingCopiesResponse([]byte(raw))
			if err != nil {
				t.Fatal(err)
			}
			var old map[string]any
			if err := json.Unmarshal([]byte(raw), &old); err != nil {
				t.Fatal(err)
			}
			want, err := json.Marshal(old)
			if err != nil {
				t.Fatal(err)
			}
			if string(want) != raw {
				t.Fatalf("old JSON=%s want literal=%s", want, raw)
			}
			// JSON's HTML escaping is shared by both writers.
			encoded, err := json.Marshal(response)
			if err != nil || string(encoded) != string(want) {
				t.Fatalf("generated=%s old=%s err=%v", encoded, want, err)
			}
		})
	}
	for _, removed := range []bool{false, true} {
		raw := fmt.Sprintf(`{"removed":%t}`, removed)
		response, err := parseWorkingCopyRemovedResponse([]byte(raw))
		if err != nil {
			t.Fatal(err)
		}
		encoded, err := json.Marshal(response)
		if err != nil || string(encoded) != raw {
			t.Fatalf("JSON=%s err=%v want=%s", encoded, err, raw)
		}
	}
	// The required slice has no omitempty: direct writers retain null versus [].
	encoded, err := json.Marshal(WorkingCopies{})
	if err != nil || string(encoded) != `{"copies":null,"idle_hours":0,"max_size_gib":0,"mode":""}` {
		t.Fatalf("nil slice JSON=%s err=%v", encoded, err)
	}
}

func TestWorkingCopiesResponseRejectsNonSchemaShapes(t *testing.T) {
	row := map[string]any{"bytes": 0, "id": "", "in_use": false, "last_used": 0, "source": ""}
	inventory := map[string]any{"copies": []any{row}, "idle_hours": 0, "max_size_gib": 0, "mode": "auto"}
	for _, family := range []struct {
		name  string
		valid map[string]any
	}{{"inventory", inventory}, {"row", row}, {"removal", map[string]any{"removed": true}}} {
		cases := map[string]string{"empty": `{}`, "null": `null`, "array": `[]`, "scalar": `true`, "malformed": `{`}
		for key := range family.valid {
			for _, wrong := range []any{nil, true, "wrong", 1, []any{}, map[string]any{}} {
				// Skip values of the correct JSON type (including arrays for copies).
				if fmt.Sprintf("%T", wrong) == fmt.Sprintf("%T", family.valid[key]) {
					continue
				}
				bad := map[string]any{}
				for field, value := range family.valid {
					bad[field] = value
				}
				bad[key] = wrong
				encoded, err := json.Marshal(bad)
				if err != nil {
					t.Fatal(err)
				}
				cases[fmt.Sprintf("wrong %s %T", key, wrong)] = string(encoded)
			}
			missing := map[string]any{}
			for field, value := range family.valid {
				if field != key {
					missing[field] = value
				}
			}
			encoded, err := json.Marshal(missing)
			if err != nil {
				t.Fatal(err)
			}
			cases["missing "+key] = string(encoded)
		}
		extra := map[string]any{"extra": "worker"}
		for key, value := range family.valid {
			extra[key] = value
		}
		encoded, err := json.Marshal(extra)
		if err != nil {
			t.Fatal(err)
		}
		cases["unknown field"] = string(encoded)
		if family.name == "row" {
			for _, number := range []string{"1.5", "9007199254740992.1", "1e-1000000000", "1e309"} {
				cases["fraction or overflow "+number] = fmt.Sprintf(`{"bytes":%s,"id":"","in_use":false,"last_used":0,"source":""}`, number)
			}
		}
		for name, raw := range cases {
			t.Run(family.name+"/"+name, func(t *testing.T) {
				var err error
				var result any
				if family.name == "removal" {
					value, parseErr := parseWorkingCopyRemovedResponse([]byte(raw))
					err = parseErr
					if value != nil {
						result = value
					}
				} else {
					if family.name == "row" {
						raw = `{"copies":[` + raw + `],"idle_hours":0,"max_size_gib":0,"mode":"auto"}`
					}
					value, parseErr := parseWorkingCopiesResponse([]byte(raw))
					err = parseErr
					if value != nil {
						result = value
					}
				}
				var requestErr *RequestError
				if result != nil || !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" {
					t.Fatalf("result=%+v err=%v; want internal 500", result, err)
				}
			})
		}
	}
}

func TestWorkingCopiesBridgeValidatesReplies(t *testing.T) {
	responsePath := filepath.Join(t.TempDir(), "response.json")
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
with open(sys.argv[1], encoding="utf-8") as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath, responsePath}, Env: os.Environ(), Timeout: 10 * time.Second}
	defer eval.Close()
	for _, removal := range []bool{false, true} {
		if err := os.WriteFile(responsePath, []byte(`{}`), 0o600); err != nil {
			t.Fatal(err)
		}
		var err error
		if removal {
			_, err = eval.RemoveWorkingCopy(context.Background(), "id", PreflightContext{})
		} else {
			_, err = eval.ListWorkingCopies(context.Background(), PreflightContext{})
		}
		var requestErr *RequestError
		if !errors.As(err, &requestErr) || requestErr.Code != "internal" {
			t.Fatalf("invalid bridge err=%v", err)
		}
		raw := `{"copies":[],"idle_hours":1.5,"max_size_gib":2.5,"mode":"auto"}`
		if removal {
			raw = `{"removed":true}`
		}
		if err := os.WriteFile(responsePath, []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
		if removal {
			_, err = eval.RemoveWorkingCopy(context.Background(), "id", PreflightContext{})
		} else {
			_, err = eval.ListWorkingCopies(context.Background(), PreflightContext{})
		}
		if err != nil {
			t.Fatal(err)
		}
	}
}
