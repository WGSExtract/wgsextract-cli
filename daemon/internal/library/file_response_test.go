package library

import (
	"encoding/json"
	"math"
	"testing"
)

type legacyLibraryFile struct {
	ID               string            `json:"id"`
	Name             string            `json:"name"`
	Kind             FileKind          `json:"kind"`
	SizeBytes        int64             `json:"size_bytes"`
	Status           FileStatus        `json:"status"`
	OnlineOnly       bool              `json:"-"`
	Generation       string            `json:"generation,omitempty"`
	Build            string            `json:"build,omitempty"`
	Ref              string            `json:"ref,omitempty"`
	RefSignature     string            `json:"-"`
	Depth            *float64          `json:"depth,omitempty"`
	DepthEstimated   bool              `json:"depth_estimated,omitempty"`
	Coverage         *CoverageSummary  `json:"coverage,omitempty"`
	Sex              string            `json:"sex,omitempty"`
	SexEvidence      *LibrarySex       `json:"sex_evidence,omitempty"`
	ObservedSex      *LibrarySex       `json:"observed_sex,omitempty"`
	Caller           string            `json:"caller,omitempty"`
	Kit              string            `json:"kit,omitempty"`
	Location         string            `json:"location,omitempty"`
	Folder           string            `json:"folder,omitempty"`
	Readiness        *LibraryReadiness `json:"readiness,omitempty"`
	Selection        *LibrarySelection `json:"selection,omitempty"`
	CompressedCopyID string            `json:"compressed_copy_id,omitempty"`
	Job              string            `json:"job,omitempty"`
	SourceIDs        []string          `json:"source_ids,omitempty"`
	ResultIDs        []string          `json:"result_ids,omitempty"`
	SourcesComplete  bool              `json:"sources_complete,omitempty"`
	CompanionIDs     []string          `json:"-"`
	Origin           Origin            `json:"origin,omitempty"`
	Primary          bool              `json:"primary,omitempty"`

	// withholdRemote is set when an enclosing genome-config.toml is unreadable/online-only,
	// causing RedactForRemote to fail closed and withhold this file from remote publication.
	withholdRemote bool
}

func TestLibraryFileResponseJSON(t *testing.T) {
	for _, tc := range []struct{ name, wire string }{
		{"minimal", `{"id":"f1","name":"sample.bam","kind":"BAM","size_bytes":0,"status":"ready"}`},
		{"full", `{"id":"f1","name":"a\u003c\u0026.bam","kind":"BAM","size_bytes":4294967296,"status":"ready","generation":"g","build":"hg38","ref":"hs38","depth":-0,"depth_estimated":true,"coverage":{"job_id":"j","scope":"whole_file","sampled":false,"chromosomes":[]},"sex":"Male","sex_evidence":{"value":"Male","method":"test","confidence":"high","declared":false},"observed_sex":{"value":"Male","method":"test","confidence":"high","declared":false},"caller":"caller","kit":"kit","location":"/a","folder":"Alice","readiness":{"index":"present","coordinate_sorted":false},"selection":{"root":"r","path":"a","file_version":"v"},"compressed_copy_id":"c","job":"j","source_ids":["s"],"result_ids":["r"],"sources_complete":true,"origin":"lab","primary":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var old legacyLibraryFile
			var generated LibraryFile
			if err := json.Unmarshal([]byte(tc.wire), &old); err != nil {
				t.Fatal(err)
			}
			if err := json.Unmarshal([]byte(tc.wire), &generated); err != nil {
				t.Fatal(err)
			}
			old.OnlineOnly, generated.OnlineOnly = true, true
			old.RefSignature, generated.RefSignature = "private", "private"
			old.CompanionIDs, generated.CompanionIDs = []string{"private"}, []string{"private"}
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
