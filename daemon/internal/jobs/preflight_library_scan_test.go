package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

const (
	minimalScanPlan = `{"depth":"deep","entries":[],"layout":"auto","origin_mode":"auto","scanned":[],"schema":"","singlets":[]}`
	scanFile        = `{"folder":"","id":0,"include":false,"name":"","origin":"generated","path":"","role":"","size":0}`
	fullScanFile    = `{"folder":"a\\b","id":1,"include":true,"name":"\u003csample\u003e","online_only":false,"origin":"lab","path":"/x\u0026y","role":"bam","size":9007199254740992}`
	fullScanPlan    = `{"depth":"quick","entries":[{"existing":"","existing_person_id":"p","files":[` + scanFile + `,` + fullScanFile + `],"folder":"/x","generated_count":1,"include":true,"key":"k","kind":"genome","lab_count":1,"name":"A","sample_id":"S"}],"layout":"multi-tester","limited":{"limit":1e+30,"reason":"files"},"origin_mode":"mixed","scanned":["/x",""],"schema":"s","singlets":[{"files":[],"folder":"","generated_count":-0,"include":false,"key":"","kind":"microarray","lab_count":0,"name":"","sample_id":""}],"skipped_links":2}`
)

func TestLibraryScanResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name, raw string
		decode    func(json.RawMessage) (any, error)
	}{
		{"minimal plan", minimalScanPlan, func(raw json.RawMessage) (any, error) { return DecodeLibraryScanPlan(raw) }},
		{"full plan", fullScanPlan, func(raw json.RawMessage) (any, error) { return DecodeLibraryScanPlan(raw) }},
		{"progress", `{"entries":2,"files":-0,"folders":1}`, func(raw json.RawMessage) (any, error) { return DecodeLibraryScanProgress(raw) }},
		{"import", `[{"added":["/a\u0026b",""],"created":true,"id":"p","name":"\u003cA\u003e"},{"added":[],"created":false,"id":"","name":""}]`, func(raw json.RawMessage) (any, error) { return decodeLibraryImportItems(raw) }},
		{"empty import", `[]`, func(raw json.RawMessage) (any, error) { return decodeLibraryImportItems(raw) }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var old any
			if err := json.Unmarshal([]byte(tc.raw), &old); err != nil {
				t.Fatal(err)
			}
			want, err := json.Marshal(old)
			if err != nil || string(want) != tc.raw {
				t.Fatalf("old=%s literal=%s err=%v", want, tc.raw, err)
			}
			response, err := tc.decode(json.RawMessage(tc.raw))
			if err != nil {
				t.Fatal(err)
			}
			got, err := json.Marshal(response)
			if err != nil || string(got) != tc.raw {
				t.Fatalf("generated=%s literal=%s err=%v", got, tc.raw, err)
			}
		})
	}
}

func TestLibraryScanPlanKeepsFingerprintsPrivate(t *testing.T) {
	raw := strings.Replace(minimalScanPlan, `"layout"`, `"fingerprints":{"0":"secret"},"layout"`, 1)
	plan, err := DecodeLibraryScanPlan(json.RawMessage(raw))
	if err != nil || plan.Fingerprints["0"] != "secret" {
		t.Fatalf("plan=%+v err=%v", plan, err)
	}
	got, err := json.Marshal(plan)
	if err != nil || string(got) != minimalScanPlan {
		t.Fatalf("got %s err=%v", got, err)
	}
}

func TestLibraryScanPlanRejectsNonSchemaShapes(t *testing.T) {
	for name, edit := range map[string][2]string{
		"unknown plan field":     {`"depth":"quick"`, `"depth":"quick","extra":1`},
		"unknown file field":     {`"id":1,`, `"id":1,"fingerprint":"f",`},
		"missing plan field":     {`"depth":"quick",`, ``},
		"missing file field":     {`"id":1,`, ``},
		"missing proposal files": {`"files":[],`, ``},
		"null array":             {`"files":[]`, `"files":null`},
		"null optional":          {`"existing":""`, `"existing":null`},
		"null string item":       {`"scanned":["/x",""]`, `"scanned":[null]`},
		"wrong type":             {`"include":true,"key"`, `"include":1,"key"`},
		"fraction":               {`"lab_count":1`, `"lab_count":1.5`},
		"underflowing fraction":  {`"lab_count":1`, `"lab_count":1e-400`},
		"negative file ID":       {`"id":1`, `"id":-1`},
		"zero skipped links":     {`"skipped_links":2`, `"skipped_links":0`},
		"unknown literal":        {`"reason":"files"`, `"reason":"time"`},
		"wrong-case field":       {`"sample_id":"S"`, `"Sample_ID":"S"`},
		"null fingerprint":       {`"depth":"quick"`, `"depth":"quick","fingerprints":{"0":null}`},
	} {
		t.Run(name, func(t *testing.T) {
			raw := strings.Replace(fullScanPlan, edit[0], edit[1], 1)
			if raw == fullScanPlan {
				t.Fatal("edit did not change the plan")
			}
			if plan, err := DecodeLibraryScanPlan(json.RawMessage(raw)); err == nil {
				t.Fatalf("accepted %+v", plan)
			}
		})
	}
	for _, raw := range []string{`null`, `[]`, `{}`, ``, `{"entries":1,"files":1}`} {
		if progress, err := DecodeLibraryScanProgress(json.RawMessage(raw)); err == nil {
			t.Errorf("accepted progress %s: %+v", raw, progress)
		}
	}
}

func TestLibraryScanStreamMatchesWholePlan(t *testing.T) {
	want, err := DecodeLibraryScanPlan(json.RawMessage(strings.Replace(fullScanPlan, `"layout"`, `"fingerprints":{"0":"f0","1":"f1"},"layout"`, 1)))
	if err != nil {
		t.Fatal(err)
	}
	var meta, proposal map[string]any
	if err := json.Unmarshal([]byte(fullScanPlan), &meta); err != nil {
		t.Fatal(err)
	}
	proposal = meta["entries"].([]any)[0].(map[string]any)
	singlet := meta["singlets"].([]any)[0]
	delete(meta, "entries")
	delete(meta, "singlets")
	delete(proposal, "files")
	encode := func(value any) json.RawMessage {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}

	got, err := DecodeLibraryScanMeta(encode(meta))
	if err != nil {
		t.Fatal(err)
	}
	for _, err := range []error{
		got.AddProposal("entries", encode(proposal)),
		got.AddFiles("entries", 0, json.RawMessage(`[`+scanFile+`]`), json.RawMessage(`{"0":"f0"}`)),
		got.AddFiles("entries", 0, json.RawMessage(`[`+fullScanFile+`]`), json.RawMessage(`{"1":"f1"}`)),
		got.AddProposal("singlets", encode(singlet)),
	} {
		if err != nil {
			t.Fatal(err)
		}
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("streamed plan=%+v whole plan=%+v", got, want)
	}

	files := json.RawMessage(`[]`)
	for name, err := range map[string]error{
		"section":        got.AddProposal("other", encode(singlet)),
		"file section":   got.AddFiles("other", 0, files, nil),
		"proposal index": got.AddFiles("entries", 1, files, nil),
		"negative index": got.AddFiles("entries", -1, files, nil),
		"missing files":  got.AddFiles("entries", 0, nil, nil),
	} {
		if err == nil {
			t.Errorf("accepted bad %s", name)
		}
	}
}

// The generated tags carry properties and requiredness; literals and minimums
// must follow the schema too.
func TestLibraryScanConstraintsMatchSchema(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "src", "wgsextract_cli", "assets", "schemas", "wgsextract.server.responses.1.schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	type property struct {
		Enum      []string `json:"enum"`
		Minimum   *float64 `json:"minimum"`
		Maximum   *float64 `json:"maximum"`
		Pattern   string   `json:"pattern"`
		MinLength *int     `json:"minLength"`
	}
	var schema struct {
		Defs map[string]json.RawMessage `json:"$defs"`
	}
	if err := json.Unmarshal(raw, &schema); err != nil {
		t.Fatal(err)
	}
	enums, minimums := map[responseField][]string{}, map[responseField]float64{}
	for _, name := range []string{"LibraryScanFile", "LibraryScanProposal", "LibraryScanLimited", "LibraryScanResult", "LibraryScanProgress", "LibraryImportItem"} {
		var definition struct {
			Properties map[string]property `json:"properties"`
			Additional *bool               `json:"additionalProperties"`
		}
		if err := json.Unmarshal(schema.Defs[name], &definition); err != nil {
			t.Fatal(err)
		}
		if definition.Additional == nil || *definition.Additional {
			t.Errorf("%s is not closed", name)
		}
		for field, prop := range definition.Properties {
			if prop.Enum != nil {
				enums[responseField{name, field}] = prop.Enum
			}
			if prop.Minimum != nil {
				minimums[responseField{name, field}] = *prop.Minimum
			}
			if prop.Maximum != nil || prop.Pattern != "" || prop.MinLength != nil {
				t.Errorf("%s.%s has a constraint the decoder doesn't check", name, field)
			}
		}
	}
	if !reflect.DeepEqual(minimums, scanMinimums) {
		t.Errorf("minimums=%v, want %v", scanMinimums, minimums)
	}
	if len(enums) != len(scanEnums) {
		t.Errorf("literals=%v, want %v", scanEnums, enums)
	}
	for key, want := range enums {
		if !slices.Equal(slices.Sorted(slices.Values(scanEnums[key])), slices.Sorted(slices.Values(want))) {
			t.Errorf("%v literals=%v, want %v", key, scanEnums[key], want)
		}
	}
}

func TestLibraryScanAndImportBridges(t *testing.T) {
	path := filepath.Join(t.TempDir(), "response.json")
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
with open(sys.argv[1], encoding="utf-8") as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath, path}, Env: os.Environ(), Timeout: 10 * time.Second}
	defer eval.Close()
	progress := `{"entries":1,"files":1,"folders":1}`
	scan := func() (any, error) { return eval.LibraryScanQuick(context.Background(), LibraryScanRequest{}) }
	importPlan := func() (any, error) { return eval.LibraryImport(context.Background(), LibraryImportRequest{}) }
	for _, tc := range []struct {
		name, raw string
		call      func() (any, error)
		message   string
	}{
		{"scan", `{"plan":` + fullScanPlan + `,"progress":` + progress + `}`, scan, ""},
		{"scan without progress", `{"plan":` + fullScanPlan + `}`, scan, "Invalid library scan response from preflight."},
		{"scan without plan", `{"progress":` + progress + `}`, scan, "Invalid library scan response from preflight."},
		{"import", `{"imported":[{"added":[],"created":false,"id":"p","name":"A"}]}`, importPlan, ""},
		{"import without items", `{}`, importPlan, "Invalid library import response from preflight."},
		{"import with incomplete item", `{"imported":[{"id":"p"}]}`, importPlan, "Invalid library import response from preflight."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.WriteFile(path, []byte(tc.raw), 0o600); err != nil {
				t.Fatal(err)
			}
			_, err := tc.call()
			if tc.message == "" {
				if err != nil {
					t.Fatal(err)
				}
				return
			}
			var requestErr *RequestError
			if !errors.As(err, &requestErr) || requestErr.Status != http.StatusInternalServerError || requestErr.Code != "internal" || requestErr.Message != tc.message {
				t.Fatalf("got %v, want %q", err, tc.message)
			}
		})
	}
}
