package library

import (
	"bytes"
	"encoding/json"
	"testing"
)

func TestRepairTargetFactoryJSON(t *testing.T) {
	for _, op := range []string{"reads/sort", "reads/index", "vcf/index", "vcf/sort", "vcf/compress"} {
		for _, tc := range []struct {
			name   string
			params map[string]any
		}{
			{"input", map[string]any{"input": "a<&.vcf"}},
			{"new_copy", map[string]any{"input": "a<&.vcf", "new_copy": true}},
			{"in_place", map[string]any{"input": "a<&.vcf", "new_copy": false}},
			{"empty", map[string]any{}},
			{"nil", nil},
		} {
			t.Run(op+"/"+tc.name, func(t *testing.T) {
				for _, path := range []string{"a<&.vcf", ""} {
					hint := makeRepairHint(op, path, tc.params)
					got, err := json.Marshal(LibraryReadiness{Repairs: []any{hint}})
					if err != nil {
						t.Fatal(err)
					}
					legacy := map[string]any{"op": op, "path": path, "params": tc.params}
					want, err := json.Marshal(LibraryReadiness{Repairs: []any{legacy}})
					if err != nil {
						t.Fatal(err)
					}
					if !bytes.Equal(got, want) {
						t.Fatalf("factory JSON=%s, former map JSON=%s", got, want)
					}
				}
			})
		}
	}
}
