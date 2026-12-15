package library

import (
	"context"
	"path/filepath"
	"testing"
)

func TestCoverageAndSexEnrichmentRespectsDeclaredOverride(t *testing.T) {
	t.Parallel()

	root := t.TempDir()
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
