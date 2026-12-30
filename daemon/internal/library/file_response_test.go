package library

import (
	"encoding/json"
	"math"
	"testing"
)

func TestLibraryFileResponseJSON(t *testing.T) {
	for _, tc := range []struct{ name, wire string }{
		{"minimal", `{"id":"f1","name":"sample.bam","kind":"BAM","size_bytes":0,"status":"ready"}`},
		{"full", `{"id":"f1","name":"a\u003c\u0026.bam","kind":"BAM","size_bytes":4294967296,"status":"ready","generation":"g","build":"hg38","ref":"hs38","depth":-0,"depth_estimated":true,"coverage":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[]},"sex":"Male","sex_evidence":{"value":"Male","method":"test","confidence":"high","declared":false},"observed_sex":{"value":"Male","method":"test","confidence":"high","declared":false},"caller":"caller","kit":"kit","location":"/a","folder":"Alice","readiness":{"index":"present","coordinate_sorted":false},"selection":{"root":"r","path":"a","file_version":"v"},"compressed_copy_id":"c","job":"j","source_ids":["s"],"result_ids":["r"],"sources_complete":true,"origin":"lab","primary":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var generated LibraryFile
			if err := json.Unmarshal([]byte(tc.wire), &generated); err != nil {
				t.Fatal(err)
			}
			generated.OnlineOnly = true
			generated.RefSignature = "private"
			generated.CompanionIDs = []string{"private"}
			after, err := json.Marshal(generated)
			if err != nil {
				t.Fatal(err)
			}
			if string(after) != tc.wire {
				t.Fatalf("generated=%s want=%s", after, tc.wire)
			}
			if generated.Depth != nil && !math.Signbit(*generated.Depth) {
				t.Fatal("negative zero lost")
			}
		})
	}
}

func TestLibraryFileCloneSchemaOnlyFields(t *testing.T) {
	flag, job := false, "j"
	original := LibraryFile{SexPending: &flag, SexRefreshing: &flag, PersonSourcesComplete: &flag, ActiveJob: &job, YSexEvidence: &LibrarySex{Value: "Male"}}
	clone := original.Clone()
	*clone.SexPending, *clone.SexRefreshing, *clone.PersonSourcesComplete = true, true, true
	*clone.ActiveJob, clone.YSexEvidence.Value = "changed", "Female"
	if *original.SexPending || *original.SexRefreshing || *original.PersonSourcesComplete || *original.ActiveJob != "j" || original.YSexEvidence.Value != "Male" {
		t.Fatal("clone aliases schema-only fields")
	}
}
