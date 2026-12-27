package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// Each literal is what the former map writer sent, so the page keeps its bytes.
func TestVariantPageResponseJSON(t *testing.T) {
	for _, raw := range []string{
		`{"next_cursor":null,"path":"","rows":[]}`,
		`{"next_cursor":"50","path":"/a\u0026b/\u003cs\u003e_variants.tsv","rows":[{"alt":"T","chrom":"chr17","gene":"BRCA1","pos":43094464,"revel":0.93},{}]}`,
		`{"disclaimer":"Research use only; not a diagnosis","next_cursor":null,"path":"é","rows":[{"acmg_class":"LP","af":1e-7,"big":9007199254740992,"gerp":-0,"large":1e+30,"nested":{"b":[1,null],"a":true},"none":null}]}`,
		`{"disclaimer":"","next_cursor":"","path":"a","rows":[]}`,
	} {
		t.Run(raw, func(t *testing.T) {
			var legacy map[string]any
			if err := json.Unmarshal([]byte(raw), &legacy); err != nil {
				t.Fatal(err)
			}
			want, err := json.Marshal(legacy)
			if err != nil {
				t.Fatal(err)
			}
			page, ok := parseVariantPage([]byte(raw))
			if !ok {
				t.Fatal("valid page was refused")
			}
			if got, err := json.Marshal(page); err != nil || string(got) != string(want) {
				t.Fatalf("generated=%s former=%s err=%v", got, want, err)
			}
		})
	}
}

func TestVariantPageRepeatedKeysUseTheLastValue(t *testing.T) {
	page, ok := parseVariantPage([]byte(`{"path":"old","path":"new","rows":[{"gene":"A"}],"rows":[{"pos":1}],"next_cursor":"1","next_cursor":null}`))
	if !ok {
		t.Fatal("valid page was refused")
	}
	if got, err := json.Marshal(page); err != nil || string(got) != `{"next_cursor":null,"path":"new","rows":[{"pos":1}]}` {
		t.Fatalf("JSON=%s err=%v", got, err)
	}
}

func TestVariantPageRejectsNonSchemaShapes(t *testing.T) {
	for _, raw := range []string{
		`null`, `[]`, `true`, `{`, `{}`,
		`{"rows":[],"next_cursor":null}`,
		`{"path":"a","next_cursor":null}`,
		`{"path":"a","rows":[]}`,
		`{"Path":"a","rows":[],"next_cursor":null}`,
		`{"path":null,"rows":[],"next_cursor":null}`,
		`{"path":1,"rows":[],"next_cursor":null}`,
		`{"path":"a","rows":null,"next_cursor":null}`,
		`{"path":"a","rows":{},"next_cursor":null}`,
		`{"path":"a","rows":[null],"next_cursor":null}`,
		`{"path":"a","rows":[[]],"next_cursor":null}`,
		`{"path":"a","rows":[],"next_cursor":1}`,
		`{"path":"a","rows":[],"next_cursor":null,"disclaimer":null}`,
		`{"path":"a","rows":[],"next_cursor":null,"disclaimer":false}`,
		`{"path":"a","rows":[],"next_cursor":null,"extra":1}`,
	} {
		t.Run(raw, func(t *testing.T) {
			if page, ok := parseVariantPage([]byte(raw)); ok || page != nil {
				t.Fatalf("accepted %+v", page)
			}
		})
	}
}

// Both bridges type variant pages and leave the other lookups open.
func TestLookupBridgesTypeOnlyVariantPages(t *testing.T) {
	responsePath := filepath.Join(t.TempDir(), "response.json")
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
with open(sys.argv[1], encoding="utf-8") as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath, responsePath}, Env: os.Environ(), Timeout: 10 * time.Second}
	defer eval.Close()
	const page = `{"next_cursor":"1","path":"a","rows":[{"pos":1}]}`
	const document = `{"extra":[1],"path":"a"}`
	for _, bridge := range []struct {
		name string
		run  func(name string) (LookupResult, error)
	}{
		{"args", func(name string) (LookupResult, error) {
			return eval.RunLookup(context.Background(), name, nil, PreflightContext{})
		}},
		{"query", func(name string) (LookupResult, error) {
			return eval.RunLookupQuery(context.Background(), name, nil, PreflightContext{})
		}},
	} {
		for _, tc := range []struct {
			lookup, reply string
			valid         bool
		}{
			{"query_variants", page, true},
			{"query_variants", document, false},
			{"report_section", document, true},
			{"read_manifest", document, true},
			{"report_section", "null", false},
		} {
			t.Run(bridge.name+"/"+tc.lookup+"/"+tc.reply, func(t *testing.T) {
				if err := os.WriteFile(responsePath, []byte(tc.reply), 0o600); err != nil {
					t.Fatal(err)
				}
				result, err := bridge.run(tc.lookup)
				if !tc.valid {
					var requestErr *RequestError
					if result != nil || !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" {
						t.Fatalf("result=%+v err=%v; want internal 500", result, err)
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				if _, typed := result.(*VariantPage); typed != (tc.lookup == "query_variants") {
					t.Fatalf("%s returned %T", tc.lookup, result)
				}
				if got, err := json.Marshal(result); err != nil || string(got) != tc.reply {
					t.Fatalf("JSON=%s err=%v want=%s", got, err, tc.reply)
				}
			})
		}
	}
}
