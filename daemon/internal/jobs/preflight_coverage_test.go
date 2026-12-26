package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"testing"
	"time"
)

func TestCoverageOutcomePreservesMapJSONBytes(t *testing.T) {
	for _, snapshot := range []string{
		`{"summary":{"chromosomes":[],"job_id":"","sampled":false,"scope":"targets"}}`,
		`{"bands_unavailable":false,"summary":{"chromosomes":[],"job_id":"j","sampled":true,"scope":"region"}}`,
		`{"bands":{"n_gaps_excluded":false,"rows":[]},"summary":{"chromosomes":[],"job_id":"j","sampled":false,"scope":"whole_file"}}`,
		`{"bands":{"n_gaps_excluded":true,"rows":[{"fractions":[-0,9007199254740992,0.3,0.4],"name":"\u003cλ\u003e"}]},"bands_unavailable":true,"summary":{"breadth_method":"exact","chromosomes":[{"breadth_pct":0,"depth":-0,"name":"chr1"}],"depth_method":"read_counts","job_id":"j","mapped_pct":0,"mean_depth":-0,"n_gaps_excluded":false,"paired":false,"read_length":9007199254740992,"region":"","sampled":false,"scope":"region","sex_evidence":{"confidence":"low","declared":false,"method":"","value":""}}}`,
	} {
		t.Run(snapshot, func(t *testing.T) {
			var old map[string]any
			if err := json.Unmarshal([]byte(snapshot), &old); err != nil {
				t.Fatal(err)
			}
			out, err := parseCoverageOutcome([]byte(snapshot))
			if err != nil {
				t.Fatal(err)
			}
			for name, value := range map[string]any{"old map": old, "generated": out} {
				encoded, err := json.Marshal(value)
				if err != nil || string(encoded) != snapshot {
					t.Fatalf("%s bytes=%s error=%v want %s", name, encoded, err, snapshot)
				}
			}
		})
	}
	// Required slices retain the former direct writer's null versus empty bytes.
	for _, tc := range []struct {
		value any
		want  string
	}{
		{CoverageBandRow{}, `{"fractions":null,"name":""}`},
		{CoverageBands{}, `{"n_gaps_excluded":false,"rows":null}`},
		{CoverageOutcome{}, `{"summary":null}`},
	} {
		raw, err := json.Marshal(tc.value)
		if err != nil || string(raw) != tc.want {
			t.Fatalf("bytes=%s error=%v want %s", raw, err, tc.want)
		}
	}
}

func TestCoverageOutcomeDecodesOnlyValidatedSummary(t *testing.T) {
	raw := []byte(`{"summary":{"region":42},"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[]}}`)
	out, err := parseCoverageOutcome(raw)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(out)
	want := `{"summary":{"chromosomes":[],"job_id":"j","sampled":false,"scope":"whole_file"}}`
	if err != nil || string(encoded) != want {
		t.Fatalf("bytes=%s error=%v want only validated summary %s", encoded, err, want)
	}
}

func TestCoverageOutcomeSummaryKeepsLegacyNumberAndStringEncoding(t *testing.T) {
	raw := []byte(`{"summary":{"scope":"region","region":"","sampled":false,"job_id":"<j>","chromosomes":[{"name":"chr1","depth":-0.0,"breadth_pct":2e0}],"read_length":9007199254740993}}`)
	var old map[string]any
	if err := json.Unmarshal(raw, &old); err != nil {
		t.Fatal(err)
	}
	out, err := parseCoverageOutcome(raw)
	if err != nil {
		t.Fatal(err)
	}
	want, err := json.Marshal(old)
	if err != nil {
		t.Fatal(err)
	}
	got, err := json.Marshal(out)
	if err != nil || string(got) != string(want) {
		t.Fatalf("got %s, error %v, want %s", got, err, want)
	}
}

func TestCoverageResponseDefinitionsRejectInvalidShapes(t *testing.T) {
	fixtures := map[string]string{
		"CoverageOutcome":    `{"summary":{"job_id":"","scope":"whole_file","sampled":false,"chromosomes":[]},"bands":{"n_gaps_excluded":false,"rows":[]},"bands_unavailable":false}`,
		"CoverageBands":      `{"n_gaps_excluded":false,"rows":[{"name":"chr1","fractions":[1]}]}`,
		"CoverageBandRow":    `{"name":"chr1","fractions":[0,1]}`,
		"CoverageSummary":    `{"job_id":"","scope":"whole_file","sampled":false,"chromosomes":[],"region":"","depth_method":"read_counts","breadth_method":"exact","n_gaps_excluded":false,"mean_depth":0,"mapped_pct":0,"read_length":0,"paired":false,"sex_evidence":{"value":"","method":"","confidence":"low","declared":false}}`,
		"CoverageChromosome": `{"name":"chr1","depth":0,"breadth_pct":0}`,
		"LibrarySex":         `{"value":"","method":"","confidence":"high","declared":false}`,
	}
	required := map[string][]string{"CoverageOutcome": {"summary"}, "CoverageBands": {"n_gaps_excluded", "rows"}, "CoverageBandRow": {"name", "fractions"}, "CoverageSummary": {"job_id", "scope", "sampled", "chromosomes"}, "CoverageChromosome": {"name"}, "LibrarySex": {"value", "method", "confidence", "declared"}}
	for definition, fixture := range fixtures {
		t.Run(definition, func(t *testing.T) {
			for _, raw := range []string{`null`, `[]`, `false`, `1`, `"text"`, `{}`, fixture + `{}`, `{"broken":`} {
				if err := validateCoverageObject([]byte(raw), definition); err == nil {
					t.Fatalf("accepted %s", raw)
				}
			}
			var base map[string]json.RawMessage
			if err := json.Unmarshal([]byte(fixture), &base); err != nil {
				t.Fatal(err)
			}
			for _, key := range required[definition] {
				raw := make(map[string]json.RawMessage)
				for k, v := range base {
					if k != key {
						raw[k] = v
					}
				}
				encoded, err := json.Marshal(raw)
				if err != nil {
					t.Fatal(err)
				}
				if err := validateCoverageObject(encoded, definition); err == nil {
					t.Fatalf("accepted missing %s: %s", key, encoded)
				}
			}
			for key, original := range base {
				for _, wrong := range []string{`null`, `[]`, `{}`, `true`, `0`, `"unknown"`, `[null]`, `["wrong"]`} {
					// Only probe values which differ in JSON type, plus invalid enums/items.
					var originalValue, wrongValue any
					if err := json.Unmarshal(original, &originalValue); err != nil {
						t.Fatal(err)
					}
					if err := json.Unmarshal([]byte(wrong), &wrongValue); err != nil {
						t.Fatal(err)
					}
					switch originalValue.(type) {
					case bool:
						if _, ok := wrongValue.(bool); ok {
							continue
						}
					case float64:
						if _, ok := wrongValue.(float64); ok {
							continue
						}
					case string:
						if _, ok := wrongValue.(string); ok && key != "scope" && key != "depth_method" && key != "breadth_method" && key != "confidence" {
							continue
						}
					case []any:
						if wrong == `[]` {
							continue
						}
					}
					raw := make(map[string]json.RawMessage)
					for k, v := range base {
						raw[k] = v
					}
					raw[key] = json.RawMessage(wrong)
					encoded, err := json.Marshal(raw)
					if err != nil {
						t.Fatal(err)
					}
					if err := validateCoverageObject(encoded, definition); err == nil {
						t.Fatalf("accepted %s=%s: %s", key, wrong, encoded)
					}
				}
			}
			base["extra"] = json.RawMessage(`{"nested":null}`)
			encoded, err := json.Marshal(base)
			if err != nil {
				t.Fatal(err)
			}
			err = validateCoverageObject(encoded, definition)
			if err == nil {
				t.Fatalf("extra property closure mismatch: %v", err)
			}
		})
	}
}

func TestJobCoverageRejectsInvalidBridgeResponse(t *testing.T) {
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, `import json, sys
json.loads(sys.stdin.readline())
print(json.dumps({"ok": True, "data": {"summary": {}}}))
`)
	eval := &PythonPreflightEvaluator{Executable: pyExec, Args: []string{scriptPath}, Timeout: 10 * time.Second}
	defer eval.Close()
	_, err := eval.JobCoverage(context.Background(), JobCoverageRequest{})
	var requestError *RequestError
	if !errors.As(err, &requestError) || requestError.Status != http.StatusInternalServerError || requestError.Code != "internal" {
		t.Fatalf("invalid bridge error=%v", err)
	}
}

func TestCoverageOutcomeRejectsDuplicateNestedFields(t *testing.T) {
	for _, raw := range []string{
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[],"region":42,"region":""}}`,
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[{"name":"chr1","name":"chr2"}]}}`,
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[],"sex_evidence":{"value":"Male","method":"","confidence":"low","confidence":"high","declared":false}}}`,
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[],"sex_evidence":{},"sex_evidence":{"value":"Male","method":"","confidence":"high","declared":false}}}`,
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[]},"bands":{"rows":[],"n_gaps_excluded":false,"n_gaps_excluded":true}}`,
		`{"summary":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[]},"bands":{"rows":[{"name":"chr1","fractions":[],"fractions":[1]}],"n_gaps_excluded":false}}`,
	} {
		if _, err := parseCoverageOutcome([]byte(raw)); err == nil {
			t.Fatalf("accepted duplicate nested field: %s", raw)
		}
	}
}
