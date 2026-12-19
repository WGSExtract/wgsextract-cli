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
