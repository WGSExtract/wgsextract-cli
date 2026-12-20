package library

import (
	"encoding/json"
	"testing"
)

type legacyLibraryReadiness struct {
	Index               string   `json:"index,omitempty"`
	IndexBlocker        string   `json:"index_blocker,omitempty"`
	VariantProblem      string   `json:"variant_problem,omitempty"`
	VariantCheckPending bool     `json:"variant_check_pending,omitempty"`
	PlainVCF            bool     `json:"plain_vcf,omitempty"`
	QuickCompress       bool     `json:"quick_compress,omitempty"`
	QuickSort           bool     `json:"quick_sort,omitempty"`
	FastqUncompressed   bool     `json:"fastq_uncompressed,omitempty"`
	CoordinateSorted    *bool    `json:"coordinate_sorted,omitempty"`
	Repairs             []any    `json:"repairs,omitempty"`
	PossibleSources     []string `json:"possible_source_names,omitempty"`
}

func TestLibraryReadinessResponseJSON(t *testing.T) {
	for _, tc := range []struct{ name, wire string }{
		{"empty", `{}`},
		{"full", `{"index":"missing","index_blocker":"blocked","variant_problem":"problem","variant_check_pending":true,"plain_vcf":true,"quick_compress":true,"quick_sort":true,"fastq_uncompressed":true,"coordinate_sorted":false,"repairs":[{"extra":{"nested":null},"op":"vcf/sort","params":{"input":"a","new_copy":false},"path":"a"}],"possible_source_names":["a","b"]}`},
		{"empty_lists", `{}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var old legacyLibraryReadiness
			var generated LibraryReadiness
			if err := json.Unmarshal([]byte(tc.wire), &old); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal([]byte(tc.wire), &generated); err != nil {
				t.Fatal(err)
			}
			if tc.name == "empty_lists" {
				old.Repairs, generated.Repairs = []any{}, []any{}
				old.PossibleSources, generated.PossibleSources = []string{}, []string{}
			}
			before, err := json.Marshal(old)
			if err != nil {
				t.Fatal(err)
			}
			after, err := json.Marshal(generated)
			if err != nil {
				t.Fatal(err)
			}
			if string(before) != tc.wire || string(after) != tc.wire {
				t.Fatalf("old=%s generated=%s want=%s", before, after, tc.wire)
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
