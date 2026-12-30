package library

import (
	"encoding/json"
	"testing"
)

func TestLibraryReadinessResponseJSON(t *testing.T) {
	for _, tc := range []struct{ name, wire string }{
		{"empty", `{}`},
		{"full", `{"index":"missing","index_blocker":"blocked","variant_problem":"problem","variant_check_pending":true,"plain_vcf":true,"quick_compress":true,"quick_sort":true,"fastq_uncompressed":true,"coordinate_sorted":false,"repairs":[{"extra":{"nested":null},"op":"vcf/sort","params":{"input":"a","new_copy":false},"path":"a"}],"possible_source_names":["a","b"]}`},
		{"empty_lists", `{}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var generated LibraryReadiness
			if err := json.Unmarshal([]byte(tc.wire), &generated); err != nil {
				t.Fatal(err)
			}
			if tc.name == "empty_lists" {
				generated.Repairs = []any{}
				generated.PossibleSources = []string{}
			}
			after, err := json.Marshal(generated)
			if err != nil {
				t.Fatal(err)
			}
			if string(after) != tc.wire {
				t.Fatalf("generated=%s want=%s", after, tc.wire)
			}
		})
	}
}
func TestLibraryReadinessSchemaOnlyJSONAndClone(t *testing.T) {
	state, size := "missing", int64(0)
	original := LibraryReadiness{CatalogReference: &state, ReferenceDownloadBytes: &size}
	raw, err := json.Marshal(original)
	if err != nil {
		t.Fatal(err)
	}
	if string(raw) != `{"catalog_reference":"missing","reference_download_bytes":0}` {
		t.Fatalf("JSON=%s", raw)
	}
	clone := original.Clone()
	*clone.CatalogReference = "installed"
	*clone.ReferenceDownloadBytes = 4294967296
	if *original.CatalogReference != "missing" || *original.ReferenceDownloadBytes != 0 {
		t.Fatal("clone aliases new fields")
	}
}
