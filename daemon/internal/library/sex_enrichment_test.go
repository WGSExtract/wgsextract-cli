package library

import (
	"context"
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func TestCoverageAndSexEnrichmentRespectsDeclaredOverride(t *testing.T) {
	t.Parallel()

	root := realTempDir(t)
	// 1. Plain allowed-path folder "byron" (no genome-config.toml, no wgsextract.sample.toml)
	byronDir := filepath.Join(root, "byron")
	byronBam := filepath.Join(byronDir, "byron.bam")
	writeFile(t, byronBam, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	// 2. Plain allowed-path folder "toni-li" with a microarray raw file
	toniDir := filepath.Join(root, "toni-li")
	toniRaw := filepath.Join(toniDir, "toni_23andme.txt")
	writeFile(t, toniRaw, []byte("# 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n"))

	// 3. Genome folder "declared" with manual Female declaration (overrides Male observed!)
	decDir := filepath.Join(root, "declared")
	decBam := filepath.Join(decDir, "declared.bam")
	writeFile(t, decBam, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(decDir, GenomeConfigFileName), []byte("schema = \"wgsextract.genome/1\"\n\n[entry]\nname = \"Declared\"\n"))
	writeFile(t, filepath.Join(decDir, WorkspaceFileName), []byte("schema = \"wgsextract.sample/1\"\n\n[override]\nsex = \"Female\"\n"))

	svc := NewService(Options{AllowedRoots: []string{root}})
	depth := 33.5
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{
		CoverageLookup: func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*CoverageSummary {
			out := make(map[string]*CoverageSummary)
			for _, tgt := range targets {
				switch filepath.Base(tgt.Path) {
				case "byron.bam", "declared.bam":
					d := depth
					out[tgt.FileID] = &CoverageSummary{
						JobID:       "cov-job",
						Scope:       "whole_file",
						MeanDepth:   &d,
						DepthMethod: "read_counts",
						Chromosomes: []CoverageChromosome{},
						SexEvidence: &LibrarySex{
							Value:      "Male",
							Method:     "chrX/chrY depth",
							Confidence: "high",
							Declared:   false,
						},
					}
				}
			}
			return out
		},
		SexLookup: func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
			out := make(map[string]*LibrarySex)
			for _, tgt := range targets {
				if filepath.Base(tgt.Path) == "toni_23andme.txt" {
					out[tgt.FileID] = &LibrarySex{
						Value:      "Female",
						Method:     "microarray sex-chromosome markers",
						Confidence: "medium",
						Declared:   false,
					}
				}
			}
			return out
		},
	})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}

	byName := make(map[string]LibraryPerson)
	for _, p := range snap.People {
		byName[p.Name] = p
	}

	// Byron hydrated from coverage receipt
	byron, ok := byName["Byron"]
	if !ok {
		byron = byName["byron"]
	}
	if byron.SexEvidence == nil || byron.SexEvidence.Value != "Male" || byron.SexEvidence.Declared {
		t.Fatalf("expected Byron person SexEvidence=Male (observed), got %+v", byron.SexEvidence)
	}
	if len(byron.Files) != 1 || byron.Files[0].ObservedSex == nil || byron.Files[0].ObservedSex.Value != "Male" {
		t.Fatalf("expected Byron file ObservedSex=Male, got %+v", byron.Files)
	}

	// Toni-Li hydrated from SexLookup receipt
	toni, ok := byName["Toni Li"]
	if !ok {
		toni = byName["toni-li"]
	}
	if toni.SexEvidence == nil || toni.SexEvidence.Value != "Female" || toni.SexEvidence.Declared {
		t.Fatalf("expected Toni person SexEvidence=Female (observed), got %+v", toni.SexEvidence)
	}
	if len(toni.Files) != 1 || toni.Files[0].ObservedSex == nil || toni.Files[0].ObservedSex.Value != "Female" {
		t.Fatalf("expected Toni file ObservedSex=Female, got %+v", toni.Files)
	}

	// Declared manual override ALWAYS wins while ObservedSex is still populated
	dec, ok := byName["Declared"]
	if !ok {
		dec = byName["declared"]
	}
	if dec.SexEvidence == nil || dec.SexEvidence.Value != "Female" || !dec.SexEvidence.Declared {
		t.Fatalf("expected Declared person SexEvidence=Female (declared), got %+v", dec.SexEvidence)
	}
	if len(dec.Files) != 1 || dec.Files[0].Sex != "Female" || dec.Files[0].SexEvidence == nil || !dec.Files[0].SexEvidence.Declared {
		t.Fatalf("expected Declared file to keep declared Female, got %+v", dec.Files)
	}
	if dec.Files[0].ObservedSex == nil || dec.Files[0].ObservedSex.Value != "Male" {
		t.Fatalf("expected Declared file to record ObservedSex=Male, got %+v", dec.Files[0].ObservedSex)
	}
}

func TestSanitizeRemoteSexStrictAllowlist(t *testing.T) {
	t.Parallel()

	lib := &Library{
		People: []LibraryPerson{
			{
				ID:   "p1",
				Name: "Alice",
				SexEvidence: &LibrarySex{
					Value:      "Female",
					Method:     "custom host note 用户 private-host.example",
					Confidence: "high",
					Declared:   false,
				},
				Files: []LibraryFile{
					{
						ID:        "f1",
						Name:      "alice.cram",
						Kind:      KindCRAM,
						SizeBytes: 1000,
						Status:    StatusReady,
						Sex:       "Female",
						SexEvidence: &LibrarySex{
							Value:      "Female",
							Method:     "chrX/chrY depth",
							Confidence: "high",
							Declared:   false,
						},
						ObservedSex: &LibrarySex{
							Value:      "Female",
							Method:     "non-ascii-path-用户-secret",
							Confidence: "medium",
							Declared:   false,
						},
						Coverage: &CoverageSummary{
							JobID: "j1",
							Scope: "whole_file",
							SexEvidence: &LibrarySex{
								Value:      "Female",
								Method:     "unlisted arbitrary method string",
								Confidence: "high",
								Declared:   false,
							},
						},
					},
				},
			},
		},
	}

	redacted := lib.RedactForRemote()
	rawBytes, err := json.Marshal(redacted)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	raw := string(rawBytes)
	for _, forbidden := range []string{"用户", "private-host.example", "unlisted arbitrary"} {
		if strings.Contains(raw, forbidden) {
			t.Fatalf("remote library leaked non-allowlisted sex method %q in %s", forbidden, raw)
		}
	}
	if redacted.People[0].SexEvidence.Method != "recorded evidence" {
		t.Fatalf("expected fallback 'recorded evidence', got %q", redacted.People[0].SexEvidence.Method)
	}
	if redacted.People[0].Files[0].SexEvidence.Method != "chrX/chrY depth" {
		t.Fatalf("expected allowlisted method preserved, got %q", redacted.People[0].Files[0].SexEvidence.Method)
	}
	if redacted.People[0].Files[0].ObservedSex.Method != "recorded evidence" {
		t.Fatalf("expected observed fallback 'recorded evidence', got %q", redacted.People[0].Files[0].ObservedSex.Method)
	}
	if redacted.People[0].Files[0].Coverage.SexEvidence.Method != "recorded evidence" {
		t.Fatalf("expected coverage sex fallback 'recorded evidence', got %q", redacted.People[0].Files[0].Coverage.SexEvidence.Method)
	}
}

func TestApplySexEnrichmentReplacesNonDeclaredCachedObservation(t *testing.T) {
	ctx := context.Background()
	svc := NewService(Options{})
	staleObs := &LibrarySex{Value: "Female", Method: "cached workspace observation", Confidence: "medium"}
	lib := &Library{
		People: []LibraryPerson{
			{
				ID:   "p-stale",
				Name: "Stale Cached",
				Files: []LibraryFile{
					{
						ID:          "f-stale",
						Name:        "sample.cram",
						Kind:        KindCRAM,
						Status:      StatusReady,
						Sex:         "Female",
						SexEvidence: staleObs.Clone(),
						ObservedSex: staleObs.Clone(),
					},
				},
			},
			{
				ID:   "p-declared",
				Name: "Declared Person",
				Files: []LibraryFile{
					{
						ID:          "f-declared",
						Name:        "declared.cram",
						Kind:        KindCRAM,
						Status:      StatusReady,
						Sex:         "Female",
						SexEvidence: &LibrarySex{Value: "Female", Method: "declared", Confidence: "high", Declared: true},
						ObservedSex: staleObs.Clone(),
					},
				},
			},
		},
	}
	locs := map[string]string{
		"f-stale":    "/tmp/sample.cram",
		"f-declared": "/tmp/declared.cram",
	}
	stamps := map[string]FileStamp{
		"f-stale":    {Size: 100, MtimeNs: 1},
		"f-declared": {Size: 100, MtimeNs: 2},
	}
	lookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
		res := make(map[string]*LibrarySex, len(targets))
		for _, target := range targets {
			res[target.FileID] = &LibrarySex{Value: "Male", Method: "chrX/chrY depth", Confidence: "high"}
		}
		return res
	}
	if err := svc.applySexEnrichment(ctx, lib, locs, stamps, Options{}, nil, false, nil, lookup); err != nil {
		t.Fatalf("applySexEnrichment: %v", err)
	}
	fStale := lib.People[0].Files[0]
	if fStale.Sex != "Male" || fStale.ObservedSex == nil || fStale.ObservedSex.Value != "Male" || lib.People[0].SexEvidence == nil || lib.People[0].SexEvidence.Value != "Male" {
		t.Fatalf("fresh detect-sex receipt did not replace non-declared cached observation: file=%+v person=%+v", fStale, lib.People[0].SexEvidence)
	}
	fDeclared := lib.People[1].Files[0]
	if fDeclared.Sex != "Female" || !fDeclared.SexEvidence.Declared || fDeclared.ObservedSex.Value != "Male" {
		t.Fatalf("manual declaration must stay authoritative while updating observed_sex: file=%+v", fDeclared)
	}
}
