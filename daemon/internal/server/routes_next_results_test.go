package server

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestIsGuidedSourceMatchSubsecondIndexMtime(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	baseSec := time.Date(2026, 12, 16, 4, 5, 54, 0, time.UTC)

	vcfData := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\nchrY\t100\n")
	vcfPath := filepath.Join(allowedDir, "sample.vcf.gz")
	if err := os.WriteFile(vcfPath, vcfData, 0o644); err != nil {
		t.Fatal(err)
	}
	vcfMtime := baseSec.Add(-5 * time.Second)
	if err := os.Chtimes(vcfPath, vcfMtime, vcfMtime); err != nil {
		t.Fatal(err)
	}
	vcfStat, err := os.Stat(vcfPath)
	if err != nil {
		t.Fatal(err)
	}
	vcfSize := vcfStat.Size()
	vcfMtimeStr := vcfStat.ModTime().UTC().Format(time.RFC3339Nano)

	idxPath := vcfPath + ".tbi"
	if err := os.WriteFile(idxPath, []byte("TBI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}

	outData := []byte(`{"haplogroup":"R1b"}`)
	outPath := filepath.Join(allowedDir, "lineage.json")
	if err := os.WriteFile(outPath, outData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(outPath, vcfMtime, vcfMtime); err != nil {
		t.Fatal(err)
	}
	outStat, err := os.Stat(outPath)
	if err != nil {
		t.Fatal(err)
	}
	outSize := outStat.Size()
	outMtimeStr := outStat.ModTime().UTC().Format(time.RFC3339Nano)

	existsTrue := true
	makeJob := func(finished string) *jobSnapshot {
		return &jobSnapshot{
			ID:       "job-guided-subsec",
			Op:       "lineage/y",
			Status:   "succeeded",
			Started:  "2026-12-16T04:05:54Z",
			Finished: finished,
			Params:   map[string]any{"input": vcfPath},
			Result: &jobResultSnapshot{
				Metrics: map[string]any{"vcf_multisample": false},
				Inputs: []jobFileRecord{{
					Path:          vcfPath,
					CanonicalPath: &vcfPath,
					Index:         idxPath,
					Kind:          "vcf",
					Fingerprint:   testWGSEFP1(t, vcfData),
					Exists:        &existsTrue,
					SizeBytes:     &vcfSize,
					Mtime:         &vcfMtimeStr,
				}},
				Outputs: []jobFileRecord{{
					Path:          outPath,
					CanonicalPath: &outPath,
					Fingerprint:   testWGSEFP1(t, outData),
					Exists:        &existsTrue,
					SizeBytes:     &outSize,
					Mtime:         &outMtimeStr,
				}},
			},
		}
	}

	cases := []struct {
		name      string
		idxMtime  time.Time
		finished  string
		wantMatch bool
	}{
		{
			name:      "whole_second_finished_Z_accepts_same_second_index_mtime",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  "2026-12-16T04:05:54Z",
			wantMatch: true,
		},
		{
			name:      "whole_second_finished_offset_accepts_end_of_same_second_index_mtime",
			idxMtime:  baseSec.Add(999 * time.Millisecond),
			finished:  "2026-12-16T04:05:54+00:00",
			wantMatch: true,
		},
		{
			name:      "whole_second_finished_Z_rejects_exact_next_second_index_mtime",
			idxMtime:  baseSec.Add(time.Second),
			finished:  "2026-12-16T04:05:54Z",
			wantMatch: false,
		},
		{
			name:      "whole_second_finished_Z_rejects_strictly_later_second_index_mtime",
			idxMtime:  baseSec.Add(1100 * time.Millisecond),
			finished:  "2026-12-16T04:05:54Z",
			wantMatch: false,
		},
		{
			name:      "explicit_zero_fraction_finished_rejects_later_same_second_index_mtime",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  "2026-12-16T04:05:54.000000000Z",
			wantMatch: false,
		},
		{
			name:      "explicit_zero_fraction_finished_accepts_exact_zero_index_mtime",
			idxMtime:  baseSec,
			finished:  "2026-12-16T04:05:54.000000000Z",
			wantMatch: true,
		},
		{
			name:      "subsecond_finished_accepts_earlier_index_mtime",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  "2026-12-16T04:05:54.5Z",
			wantMatch: true,
		},
		{
			name:      "subsecond_finished_rejects_later_index_mtime_in_same_second",
			idxMtime:  baseSec.Add(350 * time.Millisecond),
			finished:  "2026-12-16T04:05:54.2Z",
			wantMatch: false,
		},
	}

	roots := []string{allowedDir}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.Chtimes(idxPath, tc.idxMtime, tc.idxMtime); err != nil {
				t.Fatal(err)
			}
			got := isGuidedSourceMatch(context.Background(), makeJob(tc.finished), vcfPath, roots, nil)
			if got != tc.wantMatch {
				t.Fatalf("isGuidedSourceMatch(idxMtime=%s, finished=%s) = %v, want %v",
					tc.idxMtime.Format(time.RFC3339Nano),
					tc.finished,
					got, tc.wantMatch)
			}
		})
	}
}

func TestIsCurrentJobResultSubsecondConfigMtime(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// Choose a whole second ahead of current wall-clock time so os.Chtimes sets
	// MtimeNs strictly above kernel CtimeNs, making max(MtimeNs, CtimeNs) == MtimeNs
	// deterministic without any wall-clock second-boundary race.
	baseSec := time.Now().UTC().Truncate(time.Second).Add(10 * time.Second)
	baseSecZ := baseSec.Format("2006-01-02T15:04:05Z")
	baseSecZeroFrac := baseSec.Format("2006-01-02T15:04:05") + ".000000000Z"

	cfgPath := filepath.Join(base, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("version = 1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	inputData := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\n")
	inputPath := filepath.Join(allowedDir, "input.vcf.gz")
	if err := os.WriteFile(inputPath, inputData, 0o644); err != nil {
		t.Fatal(err)
	}
	fileMtime := baseSec.Add(-15 * time.Second)
	if err := os.Chtimes(inputPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	inputStat, err := os.Stat(inputPath)
	if err != nil {
		t.Fatal(err)
	}
	inputSize := inputStat.Size()
	inputMtimeStr := inputStat.ModTime().UTC().Format(time.RFC3339Nano)

	idxPath := inputPath + ".tbi"
	if err := os.WriteFile(idxPath, []byte("TBI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(idxPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}

	outData := []byte(`{"haplogroup":"R1b"}`)
	outPath := filepath.Join(allowedDir, "result.json")
	if err := os.WriteFile(outPath, outData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(outPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	outStat, err := os.Stat(outPath)
	if err != nil {
		t.Fatal(err)
	}
	outSize := outStat.Size()
	outMtimeStr := outStat.ModTime().UTC().Format(time.RFC3339Nano)

	srv := &Server{configFilePath: cfgPath}
	roots := []string{allowedDir}

	existsTrue := true
	makeJob := func(started, finished string) *jobSnapshot {
		return &jobSnapshot{
			ID:       "job-subsec",
			Op:       "lineage/y",
			Status:   "succeeded",
			Started:  started,
			Finished: finished,
			Params:   map[string]any{"input": inputPath},
			Result: &jobResultSnapshot{
				Inputs: []jobFileRecord{{
					Path:          inputPath,
					CanonicalPath: &inputPath,
					Index:         idxPath,
					Fingerprint:   testWGSEFP1(t, inputData),
					Exists:        &existsTrue,
					SizeBytes:     &inputSize,
					Mtime:         &inputMtimeStr,
				}},
				Outputs: []jobFileRecord{{
					Path:          outPath,
					CanonicalPath: &outPath,
					Fingerprint:   testWGSEFP1(t, outData),
					Exists:        &existsTrue,
					SizeBytes:     &outSize,
					Mtime:         &outMtimeStr,
				}},
			},
		}
	}

	cases := []struct {
		name        string
		cfgMtime    time.Time
		idxMtime    time.Time
		started     string
		finished    string
		wantCurrent bool
	}{
		{
			name:        "whole_second_started_Z_accepts_same_second_config_mtime",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			idxMtime:    baseSec.Add(350 * time.Millisecond),
			started:     baseSecZ,
			finished:    baseSecZ,
			wantCurrent: true,
		},
		{
			name:        "whole_second_started_offset_accepts_end_of_same_second_config_mtime",
			cfgMtime:    baseSec.Add(999 * time.Millisecond),
			idxMtime:    baseSec.Add(999 * time.Millisecond),
			started:     jobs.JobTimestamp(baseSec),
			finished:    jobs.JobTimestamp(baseSec),
			wantCurrent: true,
		},
		{
			name:        "whole_second_started_rejects_exact_next_second_config_mtime",
			cfgMtime:    baseSec.Add(time.Second),
			idxMtime:    fileMtime,
			started:     baseSecZ,
			finished:    jobs.JobTimestamp(baseSec.Add(2 * time.Second)),
			wantCurrent: false,
		},
		{
			name:        "whole_second_started_rejects_strictly_later_second_config_mtime",
			cfgMtime:    baseSec.Add(1100 * time.Millisecond),
			idxMtime:    fileMtime,
			started:     baseSecZ,
			finished:    jobs.JobTimestamp(baseSec.Add(2 * time.Second)),
			wantCurrent: false,
		},
		{
			name:        "explicit_zero_fraction_started_rejects_later_same_second_config_mtime",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			idxMtime:    fileMtime,
			started:     baseSecZeroFrac,
			finished:    jobs.JobTimestamp(baseSec.Add(2 * time.Second)),
			wantCurrent: false,
		},
		{
			name:        "explicit_zero_fraction_started_accepts_exact_zero_config_mtime",
			cfgMtime:    baseSec,
			idxMtime:    baseSec,
			started:     baseSecZeroFrac,
			finished:    baseSecZeroFrac,
			wantCurrent: true,
		},
		{
			name:        "explicit_zero_fraction_finished_rejects_later_same_second_index_mtime",
			cfgMtime:    baseSec,
			idxMtime:    baseSec.Add(350 * time.Millisecond),
			started:     baseSecZeroFrac,
			finished:    baseSecZeroFrac,
			wantCurrent: false,
		},
		{
			name:        "subsecond_started_accepts_earlier_config_mtime",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			idxMtime:    baseSec.Add(350 * time.Millisecond),
			started:     baseSec.Add(500 * time.Millisecond).Format(time.RFC3339Nano),
			finished:    baseSec.Add(600 * time.Millisecond).Format(time.RFC3339Nano),
			wantCurrent: true,
		},
		{
			name:        "subsecond_started_rejects_later_config_mtime_in_same_second",
			cfgMtime:    baseSec.Add(350 * time.Millisecond),
			idxMtime:    fileMtime,
			started:     baseSec.Add(200 * time.Millisecond).Format(time.RFC3339Nano),
			finished:    baseSec.Add(600 * time.Millisecond).Format(time.RFC3339Nano),
			wantCurrent: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.Chtimes(cfgPath, tc.cfgMtime, tc.cfgMtime); err != nil {
				t.Fatal(err)
			}
			if err := os.Chtimes(idxPath, tc.idxMtime, tc.idxMtime); err != nil {
				t.Fatal(err)
			}
			got := srv.isCurrentJobResult(context.Background(), makeJob(tc.started, tc.finished), roots)
			if got != tc.wantCurrent {
				t.Fatalf("isCurrentJobResult(cfgMtime=%s, idxMtime=%s, started=%s, finished=%s) = %v, want %v",
					tc.cfgMtime.Format(time.RFC3339Nano),
					tc.idxMtime.Format(time.RFC3339Nano),
					tc.started,
					tc.finished,
					got, tc.wantCurrent)
			}
		})
	}
}

func TestNativeJobReceiptExactNsClosesSameSecondInvalidationHole(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	jobsDir := filepath.Join(base, "jobs")

	baseSec := time.Now().UTC().Truncate(time.Second).Add(10 * time.Second)
	startTime := baseSec.Add(200 * time.Millisecond)
	finishTime := baseSec.Add(400 * time.Millisecond)
	fileMtime := baseSec.Add(-15 * time.Second)

	cfgPath := filepath.Join(base, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("version = 1\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	vcfData := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\nchrY\t100\n")
	vcfPath := filepath.Join(allowedDir, "sample.vcf.gz")
	if err := os.WriteFile(vcfPath, vcfData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(vcfPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	vcfStat, err := os.Stat(vcfPath)
	if err != nil {
		t.Fatal(err)
	}

	idxPath := vcfPath + ".tbi"
	if err := os.WriteFile(idxPath, []byte("TBI\x01"), 0o644); err != nil {
		t.Fatal(err)
	}

	outData := []byte(`{"haplogroup":"R1b"}`)
	outPath := filepath.Join(allowedDir, "result.json")
	if err := os.WriteFile(outPath, outData, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(outPath, fileMtime, fileMtime); err != nil {
		t.Fatal(err)
	}
	outStat, err := os.Stat(outPath)
	if err != nil {
		t.Fatal(err)
	}

	var clockMu sync.Mutex
	curTime := startTime
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}
	setClock := func(v time.Time) {
		clockMu.Lock()
		curTime = v
		clockMu.Unlock()
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			setClock(finishTime)
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "lineage y",
				"status":    "ok",
				"exit_code": 0,
				"metrics":   map[string]any{"vcf_multisample": false},
				"inputs": []any{map[string]any{
					"path":           vcfPath,
					"canonical_path": vcfPath,
					"index":          idxPath,
					"kind":           "vcf",
					"fingerprint":    testWGSEFP1(t, vcfData),
					"exists":         true,
					"size_bytes":     vcfStat.Size(),
					"mtime":          vcfStat.ModTime().UTC().Format(time.RFC3339Nano),
				}},
				"outputs": []any{map[string]any{
					"path":           outPath,
					"canonical_path": outPath,
					"fingerprint":    testWGSEFP1(t, outData),
					"exists":         true,
					"size_bytes":     outStat.Size(),
					"mtime":          outStat.ModTime().UTC().Format(time.RFC3339Nano),
				}},
			}
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		MaxJobs: 2,
		Now:     nowFn,
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}

	sub, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "lineage/y",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": vcfPath},
	})
	if err != nil {
		t.Fatal(err)
	}
	finalSnap, err := mgr.Wait(context.Background(), sub.ID(), 5*time.Second)
	if err != nil || finalSnap.Status() != jobs.StatusSucceeded {
		t.Fatalf("Wait failed: snap=%v err=%v", finalSnap, err)
	}

	// Verify public HTTP wire projections NEVER expose internal *_ns fields.
	for name, payload := range map[string]any{
		"summary":       finalSnap.Summary(),
		"detail":        finalSnap.Detail(true),
		"view_full":     finalSnap.View(jobs.ViewOptions{Full: true, IncludeInputs: true}),
		"view_compact":  finalSnap.View(jobs.ViewOptions{Full: false, IncludeInputs: true}),
		"view_redacted": finalSnap.View(jobs.ViewOptions{RedactRemote: true}),
	} {
		raw, merr := json.Marshal(payload)
		if merr != nil {
			t.Fatalf("marshal %s: %v", name, merr)
		}
		text := string(raw)
		if strings.Contains(text, "started_ns") || strings.Contains(text, "finished_ns") {
			t.Fatalf("public wire projection %s leaked internal ns fields: %s", name, text)
		}
	}

	verifyWithManager := func(label string, activeMgr *jobs.Manager) {
		t.Helper()
		srv := &Server{configFilePath: cfgPath}
		ws := testWorkspaceView(t, workspaceSnapshot{nativeJobs: activeMgr})
		snap, herr := srv.readJobSnapshotWithSnapshot(context.Background(), ws, sub.ID(), true)
		if herr != nil {
			t.Fatalf("%s: readJobSnapshotWithSnapshot: %v", label, herr)
		}
		roots := []string{allowedDir}

		// 1. config.toml written earlier in the same second as startTime (+100ms < +200ms) -> ACCEPTED;
		//    index written earlier in the same second as finishTime (+300ms < +400ms) -> ACCEPTED.
		if err := os.Chtimes(cfgPath, baseSec.Add(100*time.Millisecond), baseSec.Add(100*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(idxPath, baseSec.Add(300*time.Millisecond), baseSec.Add(300*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		if !srv.isCurrentJobResult(context.Background(), snap, roots) {
			t.Fatalf("%s: expected same-second earlier config (+100ms < +200ms) and index (+300ms < +400ms) to be accepted", label)
		}
		if !isGuidedSourceMatch(context.Background(), snap, vcfPath, roots, nil) {
			t.Fatalf("%s: expected guided source match to accept same-second earlier index (+300ms < +400ms)", label)
		}

		// 2. config.toml modified LATER in the SAME second as startTime (+300ms > +200ms) -> REJECTED!
		if err := os.Chtimes(cfgPath, baseSec.Add(300*time.Millisecond), baseSec.Add(300*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		if srv.isCurrentJobResult(context.Background(), snap, roots) {
			t.Fatalf("%s: expected same-second config modification AFTER start (+300ms > +200ms) to be rejected", label)
		}

		// 3. Restore config.toml before startTime, then modify index LATER in the SAME second as finishTime (+550ms > +400ms) -> REJECTED!
		if err := os.Chtimes(cfgPath, baseSec.Add(100*time.Millisecond), baseSec.Add(100*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(idxPath, baseSec.Add(550*time.Millisecond), baseSec.Add(550*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		if srv.isCurrentJobResult(context.Background(), snap, roots) {
			t.Fatalf("%s: expected same-second index modification AFTER finish (+550ms > +400ms) to be rejected by isCurrentJobResult", label)
		}
		if isGuidedSourceMatch(context.Background(), snap, vcfPath, roots, nil) {
			t.Fatalf("%s: expected same-second index modification AFTER finish (+550ms > +400ms) to be rejected by isGuidedSourceMatch", label)
		}
	}

	// Verify in-memory receipt.
	verifyWithManager("in_memory", mgr)

	// Close manager and reload durable record from disk to prove started_ns/finished_ns survive restart.
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	reloadedMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		MaxJobs: 2,
		Now:     nowFn,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer reloadedMgr.Close(context.Background())

	verifyWithManager("reloaded_from_disk", reloadedMgr)
}
