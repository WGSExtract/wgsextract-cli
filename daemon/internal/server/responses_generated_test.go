package server

import (
	"encoding/json"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestOperationsResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name string
		ops  []jobs.OperationSummary
		want string
	}{
		{name: "nil", want: `{"ops":null}`},
		{name: "empty", ops: []jobs.OperationSummary{}, want: `{"ops":[]}`},
		{name: "full", ops: []jobs.OperationSummary{{Op: "tools/list", Kind: jobs.KindQuery, Summary: "List tools", Certification: "Tested", Destructive: true}}, want: `{"ops":[{"op":"tools/list","kind":"query","summary":"List tools","certification":"Tested","destructive":true}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"ops": tc.ops}, Operations{Ops: tc.ops}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}

func TestLibrarySuggestionResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name string
		want string
	}{
		{name: "minimal", want: `{"compared":0,"incomplete":false,"matches":[],"reason":null,"status":"no_match"}`},
		{name: "missing reason with extra field", want: `{"compared":0,"extra":{"source":"worker"},"incomplete":false,"matches":[],"status":"no_match"}`},
		{name: "full", want: `{"compared":2,"incomplete":true,"matches":[{"chromosomes":3,"confidence":"strong_similarity","opposing_genotypes":4,"person_id":"person","relatedness":0.5,"shared_sites":5}],"reason":"time_limit","status":"match"}`},
		{name: "number representation", want: `{"compared":-0,"incomplete":false,"matches":[{"chromosomes":-0,"confidence":"strong_similarity","opposing_genotypes":100000000000000000000,"person_id":"person","relatedness":-0,"shared_sites":9007199254740992}],"reason":null,"status":"ambiguous"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			report, herr := validateSuggestReport([]byte(tc.want))
			if herr != nil {
				t.Fatal(herr)
			}
			for _, value := range []any{report, suggestionResponse(report)} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}

func TestInterruptedLibrarySuggestionResponseJSON(t *testing.T) {
	for _, reason := range []string{"cancelled", "time_limit"} {
		t.Run(reason, func(t *testing.T) {
			report := interruptedSuggestion(reason)
			want := `{"compared":0,"incomplete":true,"matches":[],"reason":"` + reason + `","status":"insufficient_data"}`
			for _, value := range []any{report, suggestionResponse(report)} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != want {
					t.Fatalf("JSON = %s, want %s", got, want)
				}
			}
		})
	}
}

func TestJobsResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name string
		jobs []jobs.JobSummary
		want string
	}{
		{name: "nil", want: `{"jobs":null}`},
		{name: "empty", jobs: []jobs.JobSummary{}, want: `{"jobs":[]}`},
		{name: "full", jobs: []jobs.JobSummary{{ID: "j1", Op: "file/info", Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z", Finished: "2026-01-01T00:00:01Z"}}, want: `{"jobs":[{"id":"j1","op":"file/info","status":"queued","created":"2026-01-01T00:00:00Z","finished":"2026-01-01T00:00:01Z"}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"jobs": tc.jobs}, Jobs{Jobs: tc.jobs}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}

func TestDetailedJobsResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name string
		jobs []jobs.JobDetail
		want string
	}{
		{name: "nil", want: `{"jobs":null}`},
		{name: "empty", jobs: []jobs.JobDetail{}, want: `{"jobs":[]}`},
		{name: "full", jobs: []jobs.JobDetail{{ID: "j1", Op: "file/info", Kind: jobs.KindQuery, Status: jobs.StatusQueued, Created: "2026-01-01T00:00:00Z", Lane: "query"}}, want: `{"jobs":[{"id":"j1","op":"file/info","status":"queued","created":"2026-01-01T00:00:00Z","kind":"query","supports_step_resume":false,"output_count":0,"warning_count":0,"lane":"query"}]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"jobs": tc.jobs}, DetailedJobs{Jobs: tc.jobs}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}

func TestJobHistoryRemovedResponseJSON(t *testing.T) {
	for _, tc := range []struct {
		name    string
		removed []string
		want    string
	}{
		{name: "nil", want: `{"removed":null}`},
		{name: "empty", removed: []string{}, want: `{"removed":[]}`},
		{name: "full", removed: []string{"j1", "j2"}, want: `{"removed":["j1","j2"]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, value := range []any{map[string]any{"removed": tc.removed}, JobHistoryRemoved{Removed: tc.removed}} {
				got, err := json.Marshal(value)
				if err != nil {
					t.Fatal(err)
				}
				if string(got) != tc.want {
					t.Fatalf("JSON = %s, want %s", got, tc.want)
				}
			}
		})
	}
}
