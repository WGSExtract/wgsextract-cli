package server

import (
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestNeedsPreGeneratedJobIDForIsolatedOpsAndSurfaces(t *testing.T) {
	t.Parallel()

	isolatedOps := []string{
		"lineage/y",
		"lineage/mt",
		"lineage/y-str",
		"ancestry/admixture",
		"ancestry/relate",
		"extract/hirisplex-s",
	}
	origins := []*jobs.JobOrigin{
		nil,
		{Surface: "api"},
		{Surface: "tools"},
		{Surface: "person", People: []string{"Byron"}},
		{Surface: "guided"},
		{Surface: "batch"},
	}
	for _, op := range isolatedOps {
		for _, origin := range origins {
			if !needsPreGeneratedJobID(op, origin) {
				t.Fatalf("expected needsPreGeneratedJobID(%q, %+v) = true", op, origin)
			}
		}
	}

	if !needsPreGeneratedJobID("bam/to-cram", &jobs.JobOrigin{Surface: "person"}) {
		t.Fatal("expected person surface to pre-generate job ID")
	}
	if !needsPreGeneratedJobID("bam/to-cram", &jobs.JobOrigin{Surface: "guided"}) {
		t.Fatal("expected guided surface to pre-generate job ID")
	}
	if needsPreGeneratedJobID("sign/create", &jobs.JobOrigin{Surface: "api"}) {
		t.Fatal("expected sign/create on api surface not to force pre-generated job ID")
	}
	if needsPreGeneratedJobID("info/calculate-coverage", &jobs.JobOrigin{Surface: "tools"}) {
		t.Fatal("expected info/calculate-coverage on tools surface not to force pre-generated job ID")
	}
}

func TestGenerateUUIDv4MatchesRequireUUIDv4(t *testing.T) {
	t.Parallel()

	seen := make(map[string]struct{}, 16)
	for i := 0; i < 16; i++ {
		id, err := generateUUIDv4()
		if err != nil {
			t.Fatalf("generateUUIDv4() error: %v", err)
		}
		if err := jobs.RequireUUIDv4(id); err != nil {
			t.Fatalf("generateUUIDv4() returned invalid UUIDv4 %q: %v", id, err)
		}
		if _, dup := seen[id]; dup {
			t.Fatalf("duplicate UUIDv4 generated: %q", id)
		}
		seen[id] = struct{}{}
	}
}
