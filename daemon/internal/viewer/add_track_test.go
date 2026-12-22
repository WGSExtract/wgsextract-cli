package viewer

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSupplementalTracksSupportsBAMAndCRAM(t *testing.T) {
	dir := t.TempDir()
	bamPath := filepath.Join(dir, "sample.bam")
	baiPath := bamPath + ".bai"
	cramPath := filepath.Join(dir, "sample.cram")
	craiPath := cramPath + ".crai"
	unindexedBam := filepath.Join(dir, "noindex.bam")

	for _, f := range []string{bamPath, baiPath, cramPath, craiPath, unindexedBam} {
		if err := os.WriteFile(f, []byte("stub"), 0o644); err != nil {
			t.Fatalf("write %s: %v", f, err)
		}
	}

	tracks, err := supplementalTracksWithReference(context.Background(), []string{bamPath, cramPath}, nil, nil, nil)
	if err != nil {
		t.Fatalf("supplementalTracksWithReference failed: %v", err)
	}
	if len(tracks) != 2 {
		t.Fatalf("expected 2 tracks, got %d", len(tracks))
	}
	if tracks[0].Format != "bam" || tracks[0].Type != "alignment" || tracks[0].IndexURL == "" {
		t.Fatalf("unexpected BAM track: %+v", tracks[0])
	}
	if tracks[1].Format != "cram" || tracks[1].Type != "alignment" || tracks[1].IndexURL == "" {
		t.Fatalf("unexpected CRAM track: %+v", tracks[1])
	}

	_, err = supplementalTracksWithReference(context.Background(), []string{unindexedBam}, nil, nil, nil)
	fe, ok := err.(*FileError)
	if !ok || fe.Code != "indexMissing" {
		t.Fatalf("expected indexMissing FileError for unindexed BAM, got %v", err)
	}
}

func TestAddLibraryTrackExtendsLiveSession(t *testing.T) {
	root := t.TempDir()
	refDir := filepath.Join(root, "ref")
	genomeDir := filepath.Join(root, "mygenomes")
	if err := os.MkdirAll(refDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(genomeDir, 0o755); err != nil {
		t.Fatal(err)
	}

	refFile := filepath.Join(refDir, "ref.fa")
	primaryBam := filepath.Join(genomeDir, "primary.bam")
	extraBam := filepath.Join(genomeDir, "extra.bam")
	extraBai := extraBam + ".bai"
	for _, f := range []string{refFile, primaryBam, extraBam, extraBai} {
		if err := os.WriteFile(f, []byte("stub"), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles: []string{refFile},
		Roots:          []string{refDir},
		RootKey:        "test-root-key",
		TrackFiles:     []string{primaryBam},
		Reference:      map[string]int64{"chr1": 1000},
	})
	if err != nil {
		t.Fatalf("GrantWithOptions failed: %v", err)
	}

	lib := LibraryConfig{
		ReferenceRoot:  refDir,
		ReferenceRoots: []string{refDir},
		GenomeRoots:    []string{genomeDir},
		Key:            "test-root-key",
	}

	res, err := AddLibraryTrack(context.Background(), AddLibraryTrackOptions{
		SessionID: grant.ID,
		Path:      extraBam,
		Library:   lib,
		Files:     store,
	})
	if err != nil {
		t.Fatalf("AddLibraryTrack failed: %v", err)
	}
	if res.Problem != "" || res.Track == nil {
		t.Fatalf("expected granted track, got %+v", res)
	}
	if res.Track.Format != "bam" || res.Track.Type != "alignment" || res.Track.URL == "" || res.Track.IndexURL == "" {
		t.Fatalf("unexpected added track: %+v", res.Track)
	}
	if res.Track.Headers[strings.ToLower(TokenHeader)] == "" {
		t.Fatalf("expected session viewer token header, got %+v", res.Track.Headers)
	}

	// Reject mismatched session ID.
	if _, err := store.AddTrackFiles(context.Background(), "missing-session", "test-root-key", []string{extraBam}); err == nil {
		t.Fatalf("expected error for unknown session ID")
	}
}
