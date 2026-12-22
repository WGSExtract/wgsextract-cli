package server

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

type testCoverageChromResp struct {
	Name       string   `json:"name"`
	Depth      *float64 `json:"depth"`
	BreadthPct *float64 `json:"breadth_pct"`
}

type testCoverageSummaryResp struct {
	JobID         string                  `json:"job_id"`
	Scope         string                  `json:"scope"`
	Sampled       bool                    `json:"sampled"`
	DepthMethod   string                  `json:"depth_method"`
	BreadthMethod string                  `json:"breadth_method"`
	NGapsExcluded *bool                   `json:"n_gaps_excluded"`
	MeanDepth     *float64                `json:"mean_depth"`
	MappedPct     *float64                `json:"mapped_pct"`
	ReadLength    *float64                `json:"read_length"`
	Paired        *bool                   `json:"paired"`
	Chromosomes   []testCoverageChromResp `json:"chromosomes"`
}

type testLibraryFileResp struct {
	ID             string                   `json:"id"`
	Name           string                   `json:"name"`
	Kind           string                   `json:"kind"`
	Depth          *float64                 `json:"depth"`
	DepthEstimated bool                     `json:"depth_estimated"`
	Coverage       *testCoverageSummaryResp `json:"coverage"`
}

type testLibraryPersonResp struct {
	ID    string                `json:"id"`
	Name  string                `json:"name"`
	Files []testLibraryFileResp `json:"files"`
}

type testLibraryResp struct {
	People     []testLibraryPersonResp `json:"people"`
	Unassigned []testLibraryFileResp   `json:"unassigned"`
	Version    string                  `json:"version"`
}

type testJobParamsDoc struct {
	Input  string `json:"input"`
	Quick  bool   `json:"quick,omitempty"`
	Region string `json:"region,omitempty"`
}

type testJobInputDoc struct {
	Role        string `json:"role"`
	Kind        string `json:"kind"`
	Path        string `json:"path"`
	Exists      bool   `json:"exists"`
	SizeBytes   int64  `json:"size_bytes"`
	Mtime       string `json:"mtime"`
	Fingerprint string `json:"fingerprint"`
}

type testJobMetricsDoc struct {
	ArdMapped      float64 `json:"ard_mapped"`
	ReadsMappedPct float64 `json:"reads_mapped_pct"`
	AvgReadLen     float64 `json:"avg_read_len,omitempty"`
	IsPaired       *bool   `json:"is_paired,omitempty"`
}

type testJobChromRowDoc struct {
	SeqName         string `json:"Seq Name"`
	MapARD          string `json:"Map ARD"`
	SegsMap         int64  `json:"# Segs Map"`
	BreadthCoverage string `json:"Breadth Coverage,omitempty"`
}

type testJobDetailsDoc struct {
	Region           string               `json:"region,omitempty"`
	RefinedNs        bool                 `json:"refined_ns"`
	DepthMethod      string               `json:"depth_method"`
	Chromosomes      []testJobChromRowDoc `json:"chromosomes,omitempty"`
	ChromosomeDepths map[string]float64   `json:"chromosome_depths,omitempty"`
	Breadth          map[string]float64   `json:"breadth,omitempty"`
}

type testJobResultDoc struct {
	Schema   string            `json:"schema"`
	Command  string            `json:"command"`
	Status   string            `json:"status"`
	ExitCode int               `json:"exit_code"`
	Inputs   []testJobInputDoc `json:"inputs"`
	Metrics  testJobMetricsDoc `json:"metrics"`
	Details  testJobDetailsDoc `json:"details"`
}

type testJobRecordDoc struct {
	Schema   string           `json:"schema"`
	ID       string           `json:"id"`
	Op       string           `json:"op"`
	Kind     string           `json:"kind"`
	Params   testJobParamsDoc `json:"params"`
	Status   string           `json:"status"`
	Created  string           `json:"created"`
	Started  string           `json:"started"`
	Finished string           `json:"finished"`
	ExitCode int              `json:"exit_code"`
	Result   testJobResultDoc `json:"result"`
}

func writeTypedCoverageJobJSON(t *testing.T, jobsDir string, doc testJobRecordDoc) {
	t.Helper()
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatalf("marshal job doc: %v", err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, doc.ID+".json"), raw, 0o600); err != nil {
		t.Fatalf("write job file: %v", err)
	}
}

func decodeTestLibrary(t *testing.T, raw string) testLibraryResp {
	t.Helper()
	var out testLibraryResp
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		t.Fatalf("unmarshal library: %v\nbody=%s", err, raw)
	}
	return out
}

func findTestLibraryFile(lib testLibraryResp, name string) *testLibraryFileResp {
	for i := range lib.Unassigned {
		if lib.Unassigned[i].Name == name {
			return &lib.Unassigned[i]
		}
	}
	for i := range lib.People {
		for j := range lib.People[i].Files {
			if lib.People[i].Files[j].Name == name {
				return &lib.People[i].Files[j]
			}
		}
	}
	return nil
}

func TestNextLibraryAttachesSavedCoverageSummaries(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "genomes")
	jobsDir := filepath.Join(tmp, "jobs")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
	}

	cramPath := filepath.Join(allowedDir, "byron.cram")
	cramBytes := []byte("CRAM\x03\x00test-byron-alignment-payload-2686")
	if err := os.WriteFile(cramPath, cramBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	cramInfo, err := os.Stat(cramPath)
	if err != nil {
		t.Fatal(err)
	}
	cramFP := wgseFP1ForBytes(cramBytes)
	cramMtime := cramInfo.ModTime().UTC().Format(time.RFC3339Nano)

	paired := true
	exactJobID := "5ddb7687-150b-4651-a482-945b5a27e32b"
	sampledJobID := "11111111-2222-4333-8444-555555555555"
	regionJobID := "22222222-3333-4444-8555-666666666666"

	// Older sampled job + newer exact whole-file job + even newer regional job (must be ignored for whole-file summary).
	writeTypedCoverageJobJSON(t, jobsDir, testJobRecordDoc{
		Schema:   jobs.RecordSchema,
		ID:       sampledJobID,
		Op:       "qc/coverage",
		Kind:     "job",
		Params:   testJobParamsDoc{Input: cramPath, Quick: true},
		Status:   "succeeded",
		Created:  "2026-04-10T10:00:00+00:00",
		Started:  "2026-04-10T10:00:01+00:00",
		Finished: "2026-04-10T10:01:00+00:00",
		ExitCode: 0,
		Result: testJobResultDoc{
			Schema:   "wgsextract.result/1",
			Command:  "qc coverage",
			Status:   "ok",
			ExitCode: 0,
			Inputs: []testJobInputDoc{{
				Role:        "input",
				Kind:        "cram",
				Path:        cramPath,
				Exists:      true,
				SizeBytes:   cramInfo.Size(),
				Mtime:       cramMtime,
				Fingerprint: cramFP,
			}},
			Metrics: testJobMetricsDoc{ArdMapped: 32.0, ReadsMappedPct: 97.1},
			Details: testJobDetailsDoc{
				RefinedNs:   true,
				DepthMethod: "depth of sampled 1 kb windows / effective genome length",
				Breadth:     map[string]float64{"chr1": 98.4},
			},
		},
	})
	writeTypedCoverageJobJSON(t, jobsDir, testJobRecordDoc{
		Schema:   jobs.RecordSchema,
		ID:       exactJobID,
		Op:       "qc/coverage",
		Kind:     "job",
		Params:   testJobParamsDoc{Input: cramPath},
		Status:   "succeeded",
		Created:  "2026-04-11T10:00:00+00:00",
		Started:  "2026-04-11T10:00:01+00:00",
		Finished: "2026-04-11T10:05:00+00:00",
		ExitCode: 0,
		Result: testJobResultDoc{
			Schema:   "wgsextract.result/1",
			Command:  "qc coverage",
			Status:   "ok",
			ExitCode: 0,
			Inputs: []testJobInputDoc{{
				Role:        "input",
				Kind:        "cram",
				Path:        cramPath,
				Exists:      true,
				SizeBytes:   cramInfo.Size(),
				Mtime:       cramMtime,
				Fingerprint: cramFP,
			}},
			Metrics: testJobMetricsDoc{
				ArdMapped:      34.1,
				ReadsMappedPct: 97.8,
				AvgReadLen:     150.0,
				IsPaired:       &paired,
			},
			Details: testJobDetailsDoc{
				RefinedNs:   true,
				DepthMethod: "mapped reads x mean read length / effective genome length",
				Chromosomes: []testJobChromRowDoc{
					{SeqName: "chr1", MapARD: "38", SegsMap: 50000000, BreadthCoverage: "99.2%"},
					{SeqName: "chr2", MapARD: "34", SegsMap: 48000000, BreadthCoverage: "98.9%"},
					{SeqName: "Total", MapARD: "34", SegsMap: 687800000},
				},
				ChromosomeDepths: map[string]float64{"chr1": 37.6, "chr2": 34.2},
			},
		},
	})
	writeTypedCoverageJobJSON(t, jobsDir, testJobRecordDoc{
		Schema:   jobs.RecordSchema,
		ID:       regionJobID,
		Op:       "qc/coverage",
		Kind:     "job",
		Params:   testJobParamsDoc{Input: cramPath, Region: "chr1:1-1000000"},
		Status:   "succeeded",
		Created:  "2026-04-12T10:00:00+00:00",
		Started:  "2026-04-12T10:00:01+00:00",
		Finished: "2026-04-12T10:02:00+00:00",
		ExitCode: 0,
		Result: testJobResultDoc{
			Schema:   "wgsextract.result/1",
			Command:  "qc coverage",
			Status:   "ok",
			ExitCode: 0,
			Inputs: []testJobInputDoc{{
				Role:        "input",
				Kind:        "cram",
				Path:        cramPath,
				Exists:      true,
				SizeBytes:   cramInfo.Size(),
				Mtime:       cramMtime,
				Fingerprint: cramFP,
			}},
			Metrics: testJobMetricsDoc{ArdMapped: 99.9, ReadsMappedPct: 99.9},
			Details: testJobDetailsDoc{
				Region:      "chr1:1-1000000",
				RefinedNs:   true,
				DepthMethod: "mapped reads x mean read length / effective genome length",
			},
		},
	})

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
	})

	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary:    libSvc,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	remoteHdr := map[string]string{"Cookie": remoteCookie.Name + "=" + remoteCookie.Value}

	// Desktop GET /api/next/library returns Byron's saved exact coverage summary & depth.
	resp, raw := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/library = %d %s", resp.StatusCode, raw)
	}
	lib := decodeTestLibrary(t, raw)
	byron := findTestLibraryFile(lib, "byron.cram")
	if byron == nil {
		t.Fatalf("expected byron.cram in library, got %s", raw)
	}
	if byron.Coverage == nil {
		t.Fatalf("expected file.coverage on byron.cram, got nil (body=%s)", raw)
	}
	if byron.Coverage.JobID != exactJobID {
		t.Fatalf("expected exact job_id %s, got %s", exactJobID, byron.Coverage.JobID)
	}
	if byron.Coverage.Scope != "whole_file" || byron.Coverage.Sampled {
		t.Fatalf("unexpected scope/sampled: %+v", byron.Coverage)
	}
	if byron.Coverage.MeanDepth == nil || math.Abs(*byron.Coverage.MeanDepth-34.1) > 1e-6 {
		t.Fatalf("expected mean_depth 34.1, got %v", byron.Coverage.MeanDepth)
	}
	if byron.Depth == nil || math.Abs(*byron.Depth-34.1) > 1e-6 {
		t.Fatalf("expected file.depth 34.1, got %v", byron.Depth)
	}
	if byron.DepthEstimated {
		t.Fatalf("expected depth_estimated=false for exact job")
	}
	if byron.Coverage.MappedPct == nil || math.Abs(*byron.Coverage.MappedPct-97.8) > 1e-6 {
		t.Fatalf("expected mapped_pct 97.8, got %v", byron.Coverage.MappedPct)
	}
	if len(byron.Coverage.Chromosomes) != 2 || byron.Coverage.Chromosomes[0].Name != "chr1" ||
		byron.Coverage.Chromosomes[0].Depth == nil || math.Abs(*byron.Coverage.Chromosomes[0].Depth-37.6) > 1e-6 {
		t.Fatalf("unexpected chromosomes: %+v", byron.Coverage.Chromosomes)
	}

	// Remote GET /api/next/library preserves coverage summary without leaking host paths.
	rResp, rRaw := doJSONString(t, client, http.MethodGet, remoteBase+"/api/next/library", nil, remoteHdr)
	if rResp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET /api/next/library = %d %s", rResp.StatusCode, rRaw)
	}
	rByron := findTestLibraryFile(decodeTestLibrary(t, rRaw), "byron.cram")
	if rByron == nil || rByron.Coverage == nil || rByron.Coverage.JobID != exactJobID {
		t.Fatalf("expected coverage on remote /api/next/library, got %+v", rByron)
	}

	// Removing the exact job falls back to the older sampled job (and invalidates cache!).
	if _, err := mgr.RemoveHistory([]string{exactJobID}, false, true); err != nil {
		t.Fatalf("RemoveHistory: %v", err)
	}
	resp2, raw2 := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/library after remove = %d %s", resp2.StatusCode, raw2)
	}
	byron2 := findTestLibraryFile(decodeTestLibrary(t, raw2), "byron.cram")
	if byron2 == nil || byron2.Coverage == nil || byron2.Coverage.JobID != sampledJobID {
		t.Fatalf("expected fallback to sampled job %s, got %+v", sampledJobID, byron2)
	}
	if !byron2.Coverage.Sampled || !byron2.DepthEstimated || byron2.Coverage.DepthMethod != "sampled_windows" {
		t.Fatalf("expected sampled coverage fields, got file=%+v cov=%+v", byron2, byron2.Coverage)
	}
	if byron2.Depth == nil || math.Abs(*byron2.Depth-32.0) > 1e-6 {
		t.Fatalf("expected sampled depth 32.0, got %v", byron2.Depth)
	}

	// Modifying the alignment file invalidates the fingerprint match so stale coverage is omitted.
	if err := os.WriteFile(cramPath, append(cramBytes, []byte("-changed")...), 0o644); err != nil {
		t.Fatal(err)
	}
	resp3, raw3 := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if resp3.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/library after modify = %d %s", resp3.StatusCode, raw3)
	}
	byron3 := findTestLibraryFile(decodeTestLibrary(t, raw3), "byron.cram")
	if byron3 == nil || byron3.Coverage != nil || byron3.Depth != nil {
		t.Fatalf("expected stale coverage omitted after file modification, got %+v", byron3)
	}
}

type testWorkerResultEvent struct {
	Event  string           `json:"event"`
	Result testJobResultDoc `json:"result"`
}

type typedCoverageSpawner struct {
	buildResult func(spec jobs.WorkerLaunchSpec) testJobResultDoc
}

func (s *typedCoverageSpawner) Spawn(_ context.Context, spec jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	pr, pw := io.Pipe()
	sr, sw := io.Pipe()
	res := s.buildResult(spec)
	go func() {
		defer pw.Close()
		defer sr.Close()
		_, _ = bufio.NewReader(sr).ReadBytes('\n')
		line, _ := json.Marshal(testWorkerResultEvent{Event: "result", Result: res})
		_, _ = pw.Write(append(line, '\n'))
	}()
	return &inlineWorkerProc{stdin: sw, stdout: pr}, nil
}

type typedSubmitRequestDoc struct {
	Op     string           `json:"op"`
	Kind   jobs.Kind        `json:"kind"`
	Params testJobParamsDoc `json:"params"`
}

func submitTypedCoverageJob(t *testing.T, mgr *jobs.Manager, inputPath string, quick bool) *jobs.JobSnapshot {
	t.Helper()
	raw, err := json.Marshal(typedSubmitRequestDoc{
		Op:     jobs.CoverageOp,
		Kind:   jobs.KindJob,
		Params: testJobParamsDoc{Input: inputPath, Quick: quick},
	})
	if err != nil {
		t.Fatalf("marshal submit request: %v", err)
	}
	var req jobs.SubmitRequest
	if err := json.Unmarshal(raw, &req); err != nil {
		t.Fatalf("unmarshal submit request: %v", err)
	}
	snap, err := mgr.Submit(req)
	if err != nil {
		t.Fatalf("submit %s: %v", jobs.CoverageOp, err)
	}
	if _, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second); err != nil {
		t.Fatalf("wait %s: %v", jobs.CoverageOp, err)
	}
	return snap
}

func TestNextLibraryCoverageInvalidatesOnJobCompletionAndPreservesVersion(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "genomes")
	jobsDir := filepath.Join(tmp, "jobs")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
	}

	bamPath := filepath.Join(allowedDir, "ladan.bam")
	bamBytes := []byte("BAM\x01test-ladan-alignment-payload-2686")
	if err := os.WriteFile(bamPath, bamBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	bamInfo, err := os.Stat(bamPath)
	if err != nil {
		t.Fatal(err)
	}
	bamFP := wgseFP1ForBytes(bamBytes)
	bamMtime := bamInfo.ModTime().UTC().Format(time.RFC3339Nano)

	spawner := &typedCoverageSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) testJobResultDoc {
			if quick, _ := spec.Request.Params["quick"].(bool); quick {
				return testJobResultDoc{
					Schema:   "wgsextract.result/1",
					Command:  "qc coverage",
					Status:   "ok",
					ExitCode: 0,
					Inputs: []testJobInputDoc{{
						Role:        "input",
						Kind:        "bam",
						Path:        bamPath,
						Exists:      true,
						SizeBytes:   bamInfo.Size(),
						Mtime:       bamMtime,
						Fingerprint: bamFP,
					}},
					Metrics: testJobMetricsDoc{ArdMapped: 28.5, ReadsMappedPct: 96.4},
					Details: testJobDetailsDoc{
						RefinedNs:   true,
						DepthMethod: "depth of sampled 1 kb windows / effective genome length",
						Breadth:     map[string]float64{"chr1": 97.5},
					},
				}
			}
			return testJobResultDoc{
				Schema:   "wgsextract.result/1",
				Command:  "qc coverage",
				Status:   "ok",
				ExitCode: 0,
				Inputs: []testJobInputDoc{{
					Role:        "input",
					Kind:        "bam",
					Path:        bamPath,
					Exists:      true,
					SizeBytes:   bamInfo.Size(),
					Mtime:       bamMtime,
					Fingerprint: bamFP,
				}},
				Metrics: testJobMetricsDoc{ArdMapped: 30.2, ReadsMappedPct: 98.1},
				Details: testJobDetailsDoc{
					RefinedNs:   true,
					DepthMethod: "mapped reads x mean read length / effective genome length",
					Chromosomes: []testJobChromRowDoc{
						{SeqName: "chr1", MapARD: "31", SegsMap: 42000000, BreadthCoverage: "99.1%"},
					},
					ChromosomeDepths: map[string]float64{"chr1": 31.4},
				},
			}
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
	})
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary:    libSvc,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Before any coverage job: no coverage, cache warms up.
	r0, body0 := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if r0.StatusCode != http.StatusOK {
		t.Fatalf("initial GET /api/next/library = %d %s", r0.StatusCode, body0)
	}
	lib0 := decodeTestLibrary(t, body0)
	ladan0 := findTestLibraryFile(lib0, "ladan.bam")
	if ladan0 == nil || ladan0.Coverage != nil || ladan0.Depth != nil {
		t.Fatalf("expected no coverage before job, got %+v", ladan0)
	}
	etag0 := r0.Header.Get("ETag")

	// 2. Sampled coverage job completes -> cache invalidates -> sampled summary attached, mutation Version unchanged.
	sampleJob := submitTypedCoverageJob(t, mgr, bamPath, true)
	r1, body1 := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if r1.StatusCode != http.StatusOK {
		t.Fatalf("after sample GET /api/next/library = %d %s", r1.StatusCode, body1)
	}
	lib1 := decodeTestLibrary(t, body1)
	ladan1 := findTestLibraryFile(lib1, "ladan.bam")
	if ladan1 == nil || ladan1.Coverage == nil || ladan1.Coverage.JobID != sampleJob.ID() {
		t.Fatalf("expected sampled coverage %s, got %+v", sampleJob.ID(), ladan1)
	}
	if !ladan1.DepthEstimated || ladan1.Depth == nil || math.Abs(*ladan1.Depth-28.5) > 1e-6 {
		t.Fatalf("expected estimated depth 28.5, got %+v", ladan1)
	}
	if lib1.Version != lib0.Version {
		t.Fatalf("expected pre-enrichment mutation version unchanged (%s vs %s)", lib0.Version, lib1.Version)
	}
	if r1.Header.Get("ETag") == etag0 {
		t.Fatalf("expected ETag to change after coverage attached")
	}

	// 3. Exact coverage job completes -> supersedes sampled, clears depth_estimated, also present on /v1/library.
	exactJob := submitTypedCoverageJob(t, mgr, bamPath, false)
	for _, endpoint := range []string{"/api/next/library", "/v1/library"} {
		r2, body2 := doJSONString(t, client, http.MethodGet, desktopBase+endpoint, nil, desktopHdr)
		if r2.StatusCode != http.StatusOK {
			t.Fatalf("GET %s = %d %s", endpoint, r2.StatusCode, body2)
		}
		if endpoint == "/v1/library" {
			var wire any
			decoder := json.NewDecoder(strings.NewReader(body2))
			decoder.UseNumber()
			if err := decoder.Decode(&wire); err != nil {
				t.Fatal(err)
			}
			if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "Library", wire); err != nil {
				t.Fatalf("native GET library schema: %v", err)
			}
		}
		ladan2 := findTestLibraryFile(decodeTestLibrary(t, body2), "ladan.bam")
		if ladan2 == nil || ladan2.Coverage == nil || ladan2.Coverage.JobID != exactJob.ID() {
			t.Fatalf("GET %s expected exact coverage %s, got %+v", endpoint, exactJob.ID(), ladan2)
		}
		if ladan2.DepthEstimated || ladan2.Coverage.Sampled {
			t.Fatalf("GET %s expected exact non-estimated coverage, got %+v %+v", endpoint, ladan2, ladan2.Coverage)
		}
		if ladan2.Depth == nil || math.Abs(*ladan2.Depth-30.2) > 1e-6 {
			t.Fatalf("GET %s expected depth 30.2, got %v", endpoint, ladan2.Depth)
		}
	}
}

func TestLibraryCoverageNeverResolvesUnmatchedOutsideReceipts(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX symlink test")
	}
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "genomes")
	outsideDir := filepath.Join(tmp, "outside")
	jobsDir := filepath.Join(tmp, "jobs")
	for _, d := range []string{allowedDir, outsideDir, jobsDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
	}

	cramPath := filepath.Join(allowedDir, "sample.cram")
	cramBytes := []byte("CRAM\x03\x00no-evalsymlinks-test-payload")
	if err := os.WriteFile(cramPath, cramBytes, 0o644); err != nil {
		t.Fatal(err)
	}
	cramInfo, err := os.Stat(cramPath)
	if err != nil {
		t.Fatal(err)
	}
	cramFP := wgseFP1ForBytes(cramBytes)
	cramMtime := cramInfo.ModTime().UTC().Format(time.RFC3339Nano)

	// Create an outside-root symlink pointing to the visible file: previously
	// EvalSymlinks on historical receipt paths would follow this outside link!
	outsideLink := filepath.Join(outsideDir, "escaped-alias.cram")
	if err := os.Symlink(cramPath, outsideLink); err != nil {
		t.Fatal(err)
	}

	writeTypedCoverageJobJSON(t, jobsDir, testJobRecordDoc{
		Schema:   jobs.RecordSchema,
		ID:       "99999999-1111-4222-8333-444444444444",
		Op:       "qc/coverage",
		Kind:     "job",
		Params:   testJobParamsDoc{Input: outsideLink},
		Status:   "succeeded",
		Created:  "2026-04-11T10:00:00+00:00",
		Started:  "2026-04-11T10:00:01+00:00",
		Finished: "2026-04-11T10:05:00+00:00",
		ExitCode: 0,
		Result: testJobResultDoc{
			Schema:   "wgsextract.result/1",
			Command:  "qc coverage",
			Status:   "ok",
			ExitCode: 0,
			Inputs: []testJobInputDoc{{
				Role:        "input",
				Kind:        "cram",
				Path:        outsideLink,
				Exists:      true,
				SizeBytes:   cramInfo.Size(),
				Mtime:       cramMtime,
				Fingerprint: cramFP,
			}},
			Metrics: testJobMetricsDoc{ArdMapped: 33.3, ReadsMappedPct: 98.0},
			Details: testJobDetailsDoc{
				RefinedNs:   true,
				DepthMethod: "mapped reads x mean read length / effective genome length",
			},
		},
	})

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{AllowedRoots: []string{allowedDir}})
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary:    libSvc,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	res, body := doJSONString(t, client, http.MethodGet, desktopBase+"/api/next/library", nil, desktopHdr)
	if res.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/library = %d %s", res.StatusCode, body)
	}
	got := findTestLibraryFile(decodeTestLibrary(t, body), "sample.cram")
	if got == nil {
		t.Fatalf("sample.cram missing from library")
	}
	if got.Coverage != nil || got.Depth != nil {
		t.Fatalf("outside historical receipt symlink must not be resolved or attached, got %+v", got.Coverage)
	}
}

func TestLibraryCoverageCancellationDoesNotPoisonSnapshotCache(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	if realAllowed, err := filepath.EvalSymlinks(allowedDir); err == nil {
		allowedDir = realAllowed
	}
	bamPath := filepath.Join(allowedDir, "cancel-test.bam")
	if err := os.WriteFile(bamPath, []byte("BAM\x01cancel-test-payload"), 0o644); err != nil {
		t.Fatal(err)
	}

	svc := library.NewService(library.Options{AllowedRoots: []string{allowedDir}})
	const epoch uint64 = 7
	depth := 31.5

	// 1. First request cancels during coverage lookup -> must return context.Canceled and NOT poison cache.
	cancelCtx, cancel := context.WithCancel(context.Background())
	_, err := svc.Snapshot(cancelCtx, library.SnapshotOptions{
		JobEpoch: epoch,
		CoverageLookup: func(
			_ context.Context,
			_ []library.CoverageFileTarget,
			_ func(string, library.FileStamp) string,
		) map[string]*library.CoverageSummary {
			cancel()
			return nil
		},
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled from cancelled coverage enrichment, got %v", err)
	}

	// 2. Subsequent healthy request at the SAME epoch must run coverage lookup and attach coverage!
	lookupCalls := 0
	snap, err := svc.Snapshot(context.Background(), library.SnapshotOptions{
		JobEpoch: epoch,
		CoverageLookup: func(
			_ context.Context,
			targets []library.CoverageFileTarget,
			_ func(string, library.FileStamp) string,
		) map[string]*library.CoverageSummary {
			lookupCalls++
			out := make(map[string]*library.CoverageSummary, len(targets))
			for _, tgt := range targets {
				v := depth
				out[tgt.FileID] = &library.CoverageSummary{
					JobID:       "job-after-cancel",
					Scope:       "whole_file",
					MeanDepth:   &v,
					DepthMethod: "read_counts",
				}
			}
			return out
		},
	})
	if err != nil {
		t.Fatalf("healthy Snapshot after cancel failed: %v", err)
	}
	if lookupCalls != 1 {
		t.Fatalf("expected healthy request to execute CoverageLookup once, got %d", lookupCalls)
	}
	var found *library.LibraryFile
	for i := range snap.Unassigned {
		if snap.Unassigned[i].Name == "cancel-test.bam" {
			found = &snap.Unassigned[i]
		}
	}
	for i := range snap.People {
		for j := range snap.People[i].Files {
			if snap.People[i].Files[j].Name == "cancel-test.bam" {
				found = &snap.People[i].Files[j]
			}
		}
	}
	if found == nil || found.Coverage == nil || found.Coverage.JobID != "job-after-cancel" {
		t.Fatalf("expected coverage attached after earlier cancellation, got found=%+v snap=%+v", found, snap)
	}
}
