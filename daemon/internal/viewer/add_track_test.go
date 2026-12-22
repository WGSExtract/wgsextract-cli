package viewer

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSupplementalTracksSupportsBAMAndCRAM(t *testing.T) {
	dir := t.TempDir()
	refFile := filepath.Join(dir, "grch38.fa")
	otherRef := filepath.Join(dir, "grch37.fa")
	bamPath := filepath.Join(dir, "sample.bam")
	baiPath := bamPath + ".bai"
	cramPath := filepath.Join(dir, "sample.cram")
	craiPath := cramPath + ".crai"
	unindexedBam := filepath.Join(dir, "noindex.bam")

	for _, f := range []string{refFile, otherRef, bamPath, baiPath, cramPath, craiPath, unindexedBam} {
		if err := os.WriteFile(f, []byte("stub"), 0o644); err != nil {
			t.Fatalf("write %s: %v", f, err)
		}
	}

	matchingResolver := func(_ context.Context, _ []string) (*ReferenceResult, error) {
		return &ReferenceResult{Fasta: refFile, Locus: "chr1:1-100"}, nil
	}
	mismatchResolver := func(_ context.Context, _ []string) (*ReferenceResult, error) {
		return &ReferenceResult{Fasta: otherRef, Locus: "chr1:1-100"}, nil
	}

	tracks, err := supplementalTracksWithOptions(context.Background(), []string{bamPath, cramPath}, supplementalTrackOptions{
		sessionFasta:     refFile,
		resolveReference: matchingResolver,
	})
	if err != nil {
		t.Fatalf("supplementalTracksWithOptions failed: %v", err)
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

	_, err = supplementalTracksWithOptions(context.Background(), []string{bamPath}, supplementalTrackOptions{
		sessionFasta:     refFile,
		resolveReference: mismatchResolver,
	})
	fe, ok := err.(*FileError)
	if !ok || fe.Code != "trackContigs" {
		t.Fatalf("expected trackContigs FileError for mismatched reference, got %v", err)
	}

	_, err = supplementalTracksWithOptions(context.Background(), []string{unindexedBam}, supplementalTrackOptions{
		sessionFasta:     refFile,
		resolveReference: matchingResolver,
	})
	fe, ok = err.(*FileError)
	if !ok || fe.Code != "indexMissing" {
		t.Fatalf("expected indexMissing FileError for unindexed BAM, got %v", err)
	}
}

func TestAddLibraryTrackExtendsLiveSession(t *testing.T) {
	root := realViewerTempDir(t)
	refDir := filepath.Join(root, "ref")
	genomeDir := filepath.Join(root, "mygenomes")
	otherAllowedDir := filepath.Join(root, "extra-library")
	for _, d := range []string{refDir, genomeDir, otherAllowedDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	refFile := filepath.Join(refDir, "ref.fa")
	otherRef := filepath.Join(refDir, "other.fa")
	primaryBam := filepath.Join(genomeDir, "primary.bam")
	extraBam := filepath.Join(otherAllowedDir, "extra.bam")
	extraBai := extraBam + ".bai"
	for _, f := range []string{refFile, otherRef, primaryBam, extraBam, extraBai} {
		if err := os.WriteFile(f, []byte("stub"), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	narrowScope, err := NewScope([]string{genomeDir})
	if err != nil {
		t.Fatalf("NewScope narrow failed: %v", err)
	}
	narrowAuth := func(file string) (string, error) {
		return narrowScope.Authorize(file, true)
	}

	store := NewFileStore(nil)
	grant, err := store.GrantWithOptions(context.Background(), GrantOptions{
		ReferenceFiles: []string{refFile},
		Roots:          []string{refDir},
		RootKey:        "test-root-key",
		TrackFiles:     []string{primaryBam},
		Reference:      map[string]int64{"chr1": 1000},
		ReferenceFasta: refFile,
		TrackPath:      narrowAuth,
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

	scope, err := NewScope([]string{genomeDir, otherAllowedDir})
	if err != nil {
		t.Fatalf("NewScope failed: %v", err)
	}
	multiRootAuth := func(file string) (string, error) {
		return scope.Authorize(file, true)
	}

	res, err := AddLibraryTrack(context.Background(), AddLibraryTrackOptions{
		SessionID: grant.ID,
		Path:      extraBam,
		Library:   lib,
		Files:     store,
		TrackPath: multiRootAuth,
		ResolveReference: func(_ context.Context, _ []string) (*ReferenceResult, error) {
			return &ReferenceResult{Fasta: refFile, Locus: "chr1:1-100"}, nil
		},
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

	// Reading the newly added track URL must succeed even though the original session
	// was opened with a narrower TrackPath confined only to genomeDir.
	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1"+res.Track.URL, nil)
	req.Header.Set(TokenHeader, res.Track.Headers[strings.ToLower(TokenHeader)])
	rec := httptest.NewRecorder()
	if herr := store.Serve(rec, req, res.Track.URL, lib.ReferenceRoots, lib.Key); herr != nil {
		t.Fatalf("Serve added track failed: %+v", herr)
	}
	if rec.Code != http.StatusOK || rec.Body.String() != "stub" {
		t.Fatalf("unexpected Serve response: code=%d body=%q", rec.Code, rec.Body.String())
	}

	// Reject mismatched reference FASTA on BAM addition.
	mismatch, err := AddLibraryTrack(context.Background(), AddLibraryTrackOptions{
		SessionID: grant.ID,
		Path:      extraBam,
		Library:   lib,
		Files:     store,
		TrackPath: multiRootAuth,
		ResolveReference: func(_ context.Context, _ []string) (*ReferenceResult, error) {
			return &ReferenceResult{Fasta: otherRef, Locus: "chr1:1-100"}, nil
		},
	})
	if err != nil {
		t.Fatalf("AddLibraryTrack mismatch returned error: %v", err)
	}
	if mismatch.Problem != "trackContigs" {
		t.Fatalf("expected trackContigs for mismatched reference, got %+v", mismatch)
	}

	// Reject mismatched session ID.
	if _, err := store.AddTrackFiles(context.Background(), "missing-session", "test-root-key", []string{extraBam}, multiRootAuth); err == nil {
		t.Fatalf("expected error for unknown session ID")
	}
}
