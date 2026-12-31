package jobs

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"
)

const minimalEstimate = `{"diagnostics":[],"disk":null,"download_bytes":null,"memory_bytes":null,"output_bytes":null,"params":{},"ready":true,"steps":[],"temp_bytes":null,"threads":null,"uncertainty":[],"unknown":[],"wall_time_class":null,"working_copy_mode":""}`
const fullEstimate = `{"diagnostics":[{"code":"x","download":{"id":"id","kind":"resource","label":"<X>","options":{"foo":false,"build":"hg38"}},"environment":"","field":"f","message":"m","path":"","repair":{"op":"ref/get","path":"a","params":{"flag":false},"requires_consent":true,"future":[null,{"x":-0}]},"repair_op":"ref/get","severity":"warning","tool":""}],"disk":[],"download_bytes":-0,"memory_bytes":9007199254740993,"online_only_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","online_only_references":["ref"],"output_bytes":1e30,"params":{"custom":[true,null,{"x":-0,"dose":2.5}]},"ready":false,"removal_targets":["x.bai"],"retains_combined_kit":false,"steps":["s"],"temp_bytes":0,"threads":-1,"uncertainty":[],"unknown":["disk"],"wall_time_class":"under_hour","working_copy_mode":"auto"}`
const downloadPlan = `{"kind":"public-download","plan":"abc","files":["<ref>"],"folders":["a"],"origins":["url"],"download_bytes":9007199254740993,"licences":["A","B"]}`

func assertMapBytes(t *testing.T, raw string, got any) {
	t.Helper()
	var old map[string]any
	if err := json.Unmarshal([]byte(raw), &old); err != nil {
		t.Fatal(err)
	}
	want, err := json.Marshal(old)
	if err != nil {
		t.Fatal(err)
	}
	actual, err := json.Marshal(got)
	if err != nil || string(actual) != string(want) {
		t.Fatalf("old=%s generated=%s err=%v", want, actual, err)
	}
}

func estimateFromBridge(t *testing.T, eval *PythonPreflightEvaluator, path, raw string, alternate bool) (*Estimate, error) {
	t.Helper()
	if alternate {
		raw = `{"check":true,"estimate":` + raw + `}`
	}
	if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	if alternate {
		out, err := eval.PrepareAlternateOutput(context.Background(), AlternateOutputRequest{Check: true})
		if err != nil {
			return nil, err
		}
		return out.Estimate, nil
	}
	return eval.Estimate(context.Background(), EstimateRequest{})
}

func TestEstimateBridgesStrictReplies(t *testing.T) {
	eval, path := fakeResponseBridge(t)
	for _, alternate := range []bool{false, true} {
		for _, raw := range []string{
			minimalEstimate, fullEstimate,
			strings.NewReplacer(`"foo":false,"build":"hg38"`, ``, `"ref"`, ``, `"x.bai"`, ``).Replace(fullEstimate),
		} {
			if alternate && raw != minimalEstimate {
				continue
			}
			got, err := estimateFromBridge(t, eval, path, raw, alternate)
			if err != nil {
				t.Fatal(err)
			}
			assertMapBytes(t, raw, got)
		}
		for _, bad := range []string{
			`{}`, `null`,
			strings.Replace(fullEstimate, `"ready":false`, `"ready":false,"extra":null`, 1),
			strings.Replace(fullEstimate, `"code":"x"`, `"code":"x","extra":0`, 1),
			strings.Replace(fullEstimate, `"label":"<X>"`, `"label":"<X>","extra":false`, 1),
			strings.Replace(fullEstimate, `"foo":false`, `"foo":1`, 1),
		} {
			if alternate && bad != strings.Replace(fullEstimate, `"code":"x"`, `"code":"x","extra":0`, 1) {
				continue
			}
			got, err := estimateFromBridge(t, eval, path, bad, alternate)
			assertRequestError(t, err, http.StatusInternalServerError, "internal")
			if got != nil || !strings.Contains(err.Error(), "estimate") {
				t.Fatalf("alternate=%t bad=%s got=%v err=%v", alternate, bad, got, err)
			}
		}
	}
}

func TestEstimateRejectsInvalidValues(t *testing.T) {
	for key, bad := range map[string]string{
		`"ready":false`:                `"Ready":false`,
		`"params":`:                    `"extra":`,
		`"steps":["s"]`:                `"steps":[null]`,
		`"threads":-1`:                 `"threads":9007199254740992.1`,
		`"temp_bytes":0`:               `"temp_bytes":1e-1000000000`,
		`"under_hour"`:                 `"soon"`,
		`["disk"]`:                     `["bad"]`,
		`"retains_combined_kit":false`: `"retains_combined_kit":null`,
		`"online_only_digest":"a`:      `"online_only_digest":"z`,
		`"warning"`:                    `"warn"`,
		`"tool":""`:                    `"tool":null`,
		`"repair_op":"ref/get"`:        `"repair_op":"other"`,
		`"requires_consent":true`:      `"requires_consent":false`,
		`"flag":false`:                 `"flag":null`,
		`"resource"`:                   `"other"`,
		`"foo":false`:                  `"foo":null`,
		`"label":"<X>"`:                `"other":"x"`,
		`"id":"id"`:                    `"id":null`,
	} {
		raw := strings.Replace(fullEstimate, key, bad, 1)
		fields, err := responseObject([]byte(raw))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := decodeEstimate(fields); err == nil {
			t.Errorf("accepted %s", raw)
		}
	}
}

func TestRerunDescriptionBytesAndConstraints(t *testing.T) {
	for _, raw := range []string{
		`{"kind":"offline"}`, downloadPlan,
		strings.Replace(downloadPlan, `["A","B"]`, `[]`, 1), `{"download_bytes":null,"files":[],"folders":[],"kind":"public-download","origins":[],"plan":""}`,
		strings.Replace(downloadPlan, "9007199254740993", "-0", 1),
	} {
		got, err := DecodeRerunDescription([]byte(raw))
		if err != nil {
			t.Fatal(err)
		}
		assertMapBytes(t, raw, got)
		if _, ok := got.(*DownloadRerun); ok {
			review, err := DecodeDownloadRerun([]byte(raw))
			if err != nil {
				t.Fatal(err)
			}
			assertMapBytes(t, raw, review)
		}
	}
	for _, bad := range []string{
		`{}`, `null`, `{"kind":"other"}`, `{"kind":"offline","mode":"blocked"}`, `{"kind":"public-download"}`,
		strings.Replace(downloadPlan, `"abc"`, `null`, 1),
		strings.Replace(downloadPlan, `["A","B"]`, `null`, 1),
		strings.Replace(downloadPlan, `["url"]`, `[null]`, 1),
		strings.Replace(downloadPlan, "9007199254740993", "9007199254740992.1", 1),
		strings.Replace(downloadPlan, `"plan":`, `"approval":"yes","plan":`, 1),
	} {
		if _, err := DecodeRerunDescription([]byte(bad)); err == nil {
			t.Errorf("accepted %s", bad)
		}
		if _, err := DecodeDownloadRerun([]byte(bad)); err == nil {
			t.Errorf("accepted review %s", bad)
		}
	}
}

func TestRerunAndDownloadBridges(t *testing.T) {
	eval, path := fakeResponseBridge(t)
	for _, tc := range []struct {
		raw   string
		valid bool
	}{
		{downloadPlan, true}, {`{"kind":"offline"}`, true},
		{`{"kind":"offline","extra":true}`, false},
		{strings.Replace(downloadPlan, `"plan":`, `"extra":true,"plan":`, 1), false},
	} {
		if err := os.WriteFile(path, []byte(tc.raw), 0o600); err != nil {
			t.Fatal(err)
		}
		got, err := eval.DescribeRerun(context.Background(), RerunPlanRequest{})
		if tc.valid {
			if err != nil {
				t.Fatal(err)
			}
			assertMapBytes(t, tc.raw, got)
		} else {
			assertRequestError(t, err, http.StatusInternalServerError, "internal")
		}
		if err := os.WriteFile(path, []byte(`{"review":true,"plan":`+tc.raw+`}`), 0o600); err != nil {
			t.Fatal(err)
		}
		review, err := eval.PreparePublicDownload(context.Background(), map[string]any{}, "", PreflightContext{})
		if tc.raw == downloadPlan {
			if err != nil {
				t.Fatal(err)
			}
			assertMapBytes(t, tc.raw, review.Plan)
		} else {
			assertRequestError(t, err, http.StatusInternalServerError, "internal")
		}
	}
}

var estimateModels = []string{"Diagnostic", "PublicDownloadTarget", "Estimate", "DownloadRerun", "OfflineRerun"}

func TestEstimateConstraintsMatchSchema(t *testing.T) {
	// Check both directions: the decoder must implement every constraint,
	// and it must not impose one the schema has removed.
	literal := func(value any) preflightProperty {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		return preflightProperty{Const: raw}
	}
	integerOrNull := preflightProperty{AnyOf: []preflightProperty{{Type: "integer"}, {Type: "null"}}}
	options := preflightProperty{Type: "object", Additional: &preflightProperty{AnyOf: []preflightProperty{{Type: "boolean"}, {Type: "string"}}}}
	expected := map[responseField]preflightProperty{
		{"Diagnostic", "severity"}:          {Enum: diagnosticSeverities},
		{"Diagnostic", "repair_op"}:         {Enum: repairOps},
		{"RepairHint", "op"}:                {Enum: repairOps},
		{"RepairHint", "requires_consent"}:  literal(repairRequiresConsent),
		{"RepairHint", "params"}:            options,
		{"RepairHint", "path"}:              {Type: "string"},
		{"PublicDownloadTarget", "kind"}:    {Enum: publicDownloadKinds},
		{"PublicDownloadTarget", "options"}: options,
		{"Estimate", "online_only_digest"}:  {Type: "string", Pattern: new(estimateDigest.String())},
		{"Estimate", "wall_time_class"}:     {AnyOf: []preflightProperty{{Enum: wallTimeClasses}, {Type: "null"}}},
		{"Estimate", "unknown"}:             {Type: "array", Items: &preflightProperty{Enum: estimateDimensions}},
		{"Estimate", "params"}:              {Type: "object", Additional: &preflightProperty{}},
		{"Estimate", "disk"}:                {AnyOf: []preflightProperty{{Type: "array", Items: &preflightProperty{Ref: "#/$defs/DiskEstimate"}}, {Type: "null"}}},
		{"Estimate", "threads"}:             integerOrNull,
		{"Estimate", "output_bytes"}:        integerOrNull,
		{"Estimate", "memory_bytes"}:        integerOrNull,
		{"Estimate", "temp_bytes"}:          integerOrNull,
		{"Estimate", "download_bytes"}:      integerOrNull,
		{"DownloadRerun", "download_bytes"}: integerOrNull,
		{"DownloadRerun", "kind"}:           literal(downloadRerunKind),
		{"OfflineRerun", "kind"}:            literal(offlineRerunKind),
	}
	defs := preflightDefinitions(t, slices.Concat(estimateModels, []string{"RepairHint"}))
	// validRepairHint checks the open map directly, not generated struct tags.
	hint := defs["RepairHint"]
	if (hint.Additional != nil && !*hint.Additional) || !slices.Equal(slices.Sorted(slices.Values(hint.Required)), []string{"op", "params", "path"}) {
		t.Error("RepairHint must stay open with required op, params and path")
	}
	for name, def := range defs {
		for field, prop := range def.Properties {
			key := responseField{name, field}
			want, ok := expected[key]
			if !ok {
				if !prop.structural() {
					t.Errorf("%s.%s: unhandled constraint: %s", name, field, prop)
				}
				continue
			}
			if !reflect.DeepEqual(prop.normalized(), want.normalized()) {
				t.Errorf("%s.%s: schema %s does not match decoder %s", name, field, prop, want)
			}
			delete(expected, key)
		}
	}
	for key := range expected {
		t.Errorf("missing constrained field %s.%s", key.definition, key.field)
	}
}
