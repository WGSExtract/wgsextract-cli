package jobs

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// TestHelperWorkerProcess is re-executed as a real OS subprocess by TestExecWorkerProtocolRoundTrip
// and TestExecWorkerCancelAndTreeKill so protocol tests work on Linux, macOS, and Windows with CGO_ENABLED=0.
func TestHelperWorkerProcess(t *testing.T) {
	mode := os.Getenv("WGSE_TEST_WORKER_MODE")
	if mode == "" {
		return
	}
	br := bufio.NewReader(os.Stdin)
	line, err := br.ReadString('\n')
	if err != nil {
		fmt.Fprintf(os.Stderr, "helper worker read request error: %v\n", err)
		os.Exit(2)
	}
	var req WorkerRequest
	if err := json.Unmarshal([]byte(line), &req); err != nil {
		fmt.Fprintf(os.Stderr, "helper worker bad request json: %v\n", err)
		os.Exit(3)
	}

	switch mode {
	case "roundtrip":
		fmt.Fprintln(os.Stderr, "helper worker stderr diagnostic line")
		fmt.Fprintln(os.Stdout, `{"event":"invocation","invocation":{"argv":["wgsextract","qc","coverage"],"shell":"posix","command":"wgsextract qc coverage"}}`)
		fmt.Fprintln(os.Stdout, `{"event":"progress","stage":"start","step":"qc/coverage","message":"starting","fraction":0.0,"fraction_scope":"job"}`)
		fmt.Fprintln(os.Stdout, "plain non-json tool output routed to job log")
		fmt.Fprintln(os.Stdout, `{"event":"progress","stage":"scan","step":"depth","step_status":"running","message":"scanning","fraction":0.5,"fraction_scope":"step","working_copy":{"bytes":4096,"idle_hours":24}}`)
		res := map[string]any{
			"event": "result",
			"result": map[string]any{
				"status":    "ok",
				"exit_code": 0,
				"op":        req.Op,
				"outputs": []map[string]any{
					{"path": "/tmp/sample_coverage.json", "exists": true},
				},
				"warnings":   []string{},
				"provenance": map[string]any{"tool": "test-worker"},
				"schema":     "wgsextract.result/1",
			},
		}
		enc, _ := json.Marshal(res)
		fmt.Fprintln(os.Stdout, string(enc))
		os.Exit(0)

	case "graceful_cancel":
		fmt.Fprintln(os.Stdout, `{"event":"progress","stage":"running","step":"wait","message":"waiting for cancel"}`)
		for {
			l, rerr := br.ReadString('\n')
			if strings.TrimSpace(l) == "cancel" || rerr != nil {
				fmt.Fprintln(os.Stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130,"error":{"kind":"cancelled","message":"Worker honoured cancel."}}}`)
				os.Exit(0)
			}
		}

	case "stubborn_ignore_cancel":
		fmt.Fprintln(os.Stdout, `{"event":"progress","stage":"running","step":"stuck","message":"ignoring cancel"}`)
		// Ignore stdin cancel and sleep until killed by runner.TerminateProcessTree.
		time.Sleep(30 * time.Second)
		os.Exit(0)

	default:
		os.Exit(4)
	}
}

// --- In-process fake worker spawner for fast deterministic concurrency tests ---

type fakeWorker struct {
	mu          sync.Mutex
	stdinR      *io.PipeReader
	stdinW      *io.PipeWriter
	stdoutR     *io.PipeReader
	stdoutW     *io.PipeWriter
	doneCh      chan struct{}
	termCh      chan struct{}
	exitCode    int
	signalName  string
	terminated  bool
	run         func(ctx context.Context, req WorkerRequest, stdin io.Reader, stdout io.Writer, stderr io.Writer, termCh <-chan struct{}) (int, string)
	stderr      io.Writer
	spec        WorkerLaunchSpec
	startedOnce sync.Once
}

func newFakeWorker(spec WorkerLaunchSpec, run func(ctx context.Context, req WorkerRequest, stdin io.Reader, stdout io.Writer, stderr io.Writer, termCh <-chan struct{}) (int, string)) *fakeWorker {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	fw := &fakeWorker{
		stdinR:  inR,
		stdinW:  inW,
		stdoutR: outR,
		stdoutW: outW,
		doneCh:  make(chan struct{}),
		termCh:  make(chan struct{}),
		run:     run,
		stderr:  spec.Stderr,
		spec:    spec,
	}
	go fw.loop()
	return fw
}

func (f *fakeWorker) loop() {
	defer close(f.doneCh)
	defer f.stdoutW.Close()
	defer f.stdinR.Close()

	br := bufio.NewReader(f.stdinR)
	line, err := br.ReadBytes('\n')
	if err != nil {
		f.mu.Lock()
		f.exitCode = 130
		f.mu.Unlock()
		return
	}
	var req WorkerRequest
	if err := json.Unmarshal(line, &req); err != nil {
		f.mu.Lock()
		f.exitCode = 2
		f.mu.Unlock()
		return
	}
	code, sig := f.run(context.Background(), req, br, f.stdoutW, f.stderr, f.termCh)
	f.mu.Lock()
	f.exitCode = code
	f.signalName = sig
	f.mu.Unlock()
}

func (f *fakeWorker) PID() int              { return 99999 }
func (f *fakeWorker) Stdin() io.WriteCloser { return f.stdinW }
func (f *fakeWorker) Stdout() io.ReadCloser { return f.stdoutR }

func (f *fakeWorker) Wait() (int, string, error) {
	<-f.doneCh
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.exitCode, f.signalName, nil
}

func (f *fakeWorker) Terminate(_ context.Context, _ time.Duration) error {
	f.mu.Lock()
	if !f.terminated {
		f.terminated = true
		close(f.termCh)
	}
	f.mu.Unlock()
	_ = f.stdinW.Close()
	<-f.doneCh
	return nil
}

type fakeSpawner struct {
	mu      sync.Mutex
	handler func(spec WorkerLaunchSpec) *fakeWorker
	spawned []WorkerLaunchSpec
}

func (s *fakeSpawner) Spawn(_ context.Context, spec WorkerLaunchSpec) (WorkerProcess, error) {
	s.mu.Lock()
	s.spawned = append(s.spawned, spec)
	h := s.handler
	s.mu.Unlock()
	return h(spec), nil
}

func ptrStr(s string) *string { return &s }
func ptrInt(i int) *int       { return &i }
func ptrFloat(f float64) *float64 {
	return &f
}
func ptrBool(b bool) *bool { return &b }

// --- Tests ---

func TestRecordPersistencePermissionsAndProjection(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	rerunID := "20260101-000000-abcdef"
	rec := &JobRecord{
		Schema: RecordSchema,
		ID:     "20260102-120000-123456",
		Op:     "call/small",
		Kind:   KindJob,
		Params: map[string]any{
			"input":       filepath.Join(dir, "sample.bam"),
			"caller":      "deepvariant",
			"restart":     false,
			"force_steps": []any{},
		},
		Status:   StatusSucceeded,
		Created:  "2026-01-02T12:00:00+00:00",
		Started:  ptrStr("2026-01-02T12:00:01+00:00"),
		Finished: ptrStr("2026-01-02T12:05:00+00:00"),
		ExitCode: ptrInt(0),
		WorkingCopy: &WorkingCopyUsage{
			Bytes:     8192,
			IdleHours: 12,
		},
		Result: map[string]any{
			"status":     "ok",
			"manifest":   filepath.Join(dir, "out", "manifest.json"),
			"provenance": map[string]any{"version": "1.0"},
			"schema":     "wgsextract.result/1",
			"empty_list": []any{},
			"empty_map":  map[string]any{},
			"inputs":     []any{map[string]any{"path": filepath.Join(dir, "sample.bam")}},
			"outputs": []any{
				map[string]any{
					"path":           filepath.Join(dir, "out", "calls.vcf.gz"),
					"canonical_path": filepath.Join(dir, "out", "calls.vcf.gz"),
					"index":          filepath.Join(dir, "out", "calls.vcf.gz.tbi"),
					"exists":         true,
				},
			},
			"warnings": []any{"low depth on chrY"},
		},
		Invocation: &JobInvocation{
			Argv:    []string{"wgsextract", "call", "small"},
			Shell:   "posix",
			Command: "wgsextract call small",
		},
		Origin: &JobOrigin{
			Surface: "person",
			People:  []string{"Alice"},
		},
		RerunOf:   &rerunID,
		ServerPID: os.Getpid(),
	}

	if err := SaveRecord(dir, rec); err != nil {
		t.Fatalf("SaveRecord: %v", err)
	}

	jsonPath := filepath.Join(dir, rec.ID+".json")
	rerunPath := filepath.Join(dir, rec.ID+".rerun")

	if runtime.GOOS != "windows" {
		for _, p := range []string{jsonPath, rerunPath} {
			info, err := os.Stat(p)
			if err != nil {
				t.Fatalf("stat %s: %v", p, err)
			}
			if info.Mode().Perm() != 0o600 {
				t.Fatalf("%s mode = %04o, want 0600", p, info.Mode().Perm())
			}
		}
	}

	// Ensure rerun_of is NOT embedded inside <id>.json (stored in .rerun sidecar like job_record.py).
	raw, err := os.ReadFile(jsonPath)
	if err != nil {
		t.Fatalf("read json: %v", err)
	}
	if strings.Contains(string(raw), "rerun_of") {
		t.Fatalf("expected rerun_of in sidecar, not inside <id>.json: %s", string(raw))
	}

	loaded, err := ReadRecord(jsonPath)
	if err != nil {
		t.Fatalf("ReadRecord: %v", err)
	}
	if loaded.ID != rec.ID || loaded.RerunOf == nil || *loaded.RerunOf != rerunID {
		t.Fatalf("loaded record mismatch: id=%q rerun_of=%v", loaded.ID, loaded.RerunOf)
	}
	if loaded.WorkingCopy == nil || loaded.WorkingCopy.Bytes != 8192 {
		t.Fatalf("working_copy lost on roundtrip: %+v", loaded.WorkingCopy)
	}

	snap := NewJobSnapshot(loaded, nil)

	// Full desktop view keeps params, invocation, inputs, origin.people, provenance, schema.
	desktopView := snap.View(ViewOptions{
		Full:              true,
		IncludeInvocation: true,
		IncludeInputs:     true,
	})
	if len(desktopView.Params) == 0 {
		t.Fatalf("desktop full view missing params")
	}
	if desktopView.Invocation == nil || desktopView.Invocation.Command != "wgsextract call small" {
		t.Fatalf("desktop full view missing invocation")
	}
	if desktopView.Inputs == nil || len(desktopView.Inputs.Paths) != 1 {
		t.Fatalf("desktop full view missing inputs: %+v", desktopView.Inputs)
	}
	if desktopView.Origin == nil || len(desktopView.Origin.People) != 1 || desktopView.Origin.People[0] != "Alice" {
		t.Fatalf("desktop full view missing origin.people: %+v", desktopView.Origin)
	}
	if _, hasProv := desktopView.Result["provenance"]; !hasProv {
		t.Fatalf("desktop full view missing provenance")
	}

	// Compact desktop view drops params/provenance/schema/empty entries and sets recipe_selector.
	compactView := snap.View(ViewOptions{})
	if compactView.Params != nil {
		t.Fatalf("compact view must omit params")
	}
	if compactView.RecipeSelector != "deepvariant" {
		t.Fatalf("compact view recipe_selector = %q, want deepvariant", compactView.RecipeSelector)
	}
	quickCov := NewJobSnapshot(&JobRecord{
		ID:     "20260101-000000-quick1",
		Op:     "qc/coverage",
		Kind:   KindJob,
		Params: map[string]any{"input": "/data/sample.cram", "quick": true},
		Status: StatusSucceeded,
	}, nil)
	if got := quickCov.View(ViewOptions{}).RecipeSelector; got != "quick" {
		t.Fatalf("compact view qc/coverage quick recipe_selector = %q, want quick", got)
	}
	for _, target := range []string{"cram", "bam", "fastq", "ubam"} {
		if got := recipeSelector("reads/convert", map[string]any{"to": target}); got != target {
			t.Fatalf("recipeSelector(reads/convert, %q) = %q, want %q", target, got, target)
		}
	}
	if got := recipeSelector("reads/convert", map[string]any{"to": "/etc/passwd"}); got != "" {
		t.Fatalf("recipeSelector(reads/convert, invalid) = %q, want empty", got)
	}
	ubamIn := DisplayInputs("reads/convert", map[string]any{
		"to": "ubam",
		"r1": filepath.Join(dir, "reads_R1.fastq.gz"),
		"r2": filepath.Join(dir, "reads_R2.fastq.gz"),
	})
	if ubamIn == nil || len(ubamIn.Paths) != 2 || ubamIn.Paths[0] != filepath.Join(dir, "reads_R1.fastq.gz") || ubamIn.Paths[1] != filepath.Join(dir, "reads_R2.fastq.gz") {
		t.Fatalf("DisplayInputs(reads/convert ubam) = %+v, want 2 FASTQ paths", ubamIn)
	}
	fastqIn := DisplayInputs("reads/convert", map[string]any{
		"to":    "fastq",
		"input": filepath.Join(dir, "sample.bam"),
		"r1":    filepath.Join(dir, "out_R1.fastq.gz"),
		"r2":    filepath.Join(dir, "out_R2.fastq.gz"),
	})
	if fastqIn == nil || len(fastqIn.Paths) != 1 || fastqIn.Paths[0] != filepath.Join(dir, "sample.bam") {
		t.Fatalf("DisplayInputs(reads/convert fastq) = %+v, want only input BAM", fastqIn)
	}
	if got := recipeSelector("qc/multiqc", map[string]any{"metrics_only": true}); got != "metrics" {
		t.Fatalf("recipeSelector(qc/multiqc, metrics_only=true) = %q, want metrics", got)
	}
	if got := recipeSelector("qc/multiqc", map[string]any{"metrics_only": false}); got != "" {
		t.Fatalf("recipeSelector(qc/multiqc, metrics_only=false) = %q, want empty", got)
	}
	for _, tc := range []struct {
		op     string
		params map[string]any
		want   string
	}{
		{op: "ref/index", params: map[string]any{"aligner": "bwa"}, want: ""},
		{op: "ref/index", params: map[string]any{"dense_sa": true}, want: "dense-sa"},
		{op: "ref/check", params: map[string]any{}, want: ""},
		{op: "ref/check", params: map[string]any{"count_ns": true}, want: "count-ns"},
	} {
		if got := recipeSelector(tc.op, tc.params); got != tc.want {
			t.Fatalf("recipeSelector(%q, %v) = %q, want %q", tc.op, tc.params, got, tc.want)
		}
		rec := &JobRecord{
			ID:      "sel-job",
			Op:      tc.op,
			Kind:    KindJob,
			Params:  tc.params,
			Status:  StatusSucceeded,
			Created: "2026-12-16T00:00:00Z",
		}
		for label, detail := range map[string]JobDetail{
			"Detail":       rec.Detail(nil, false),
			"RemoteDetail": rec.RemoteDetail(nil),
		} {
			raw, merr := json.Marshal(detail)
			if merr != nil {
				t.Fatalf("%s marshal: %v", label, merr)
			}
			var decoded map[string]any
			if uerr := json.Unmarshal(raw, &decoded); uerr != nil {
				t.Fatalf("%s unmarshal: %v", label, uerr)
			}
			gotSel, _ := decoded["recipe_selector"].(string)
			if gotSel != tc.want {
				t.Fatalf("%s(%q, %v) recipe_selector = %q, want %q", label, tc.op, tc.params, gotSel, tc.want)
			}
		}
	}
	if _, hasProv := compactView.Result["provenance"]; hasProv {
		t.Fatalf("compact view must strip provenance")
	}
	if _, hasEmpty := compactView.Result["empty_list"]; hasEmpty {
		t.Fatalf("compact view must strip empty lists")
	}

	// Remote redacted view strictly strips secrets/local paths even if Full/IncludeInvocation/IncludeInputs are requested.
	remoteView := snap.View(ViewOptions{
		Full:              true,
		IncludeInvocation: true,
		IncludeInputs:     true,
		RedactRemote:      true,
	})
	if remoteView.Params != nil || remoteView.Invocation != nil || remoteView.Inputs != nil {
		t.Fatalf("remote view leaked desktop-only fields: %+v", remoteView)
	}
	if remoteView.Origin == nil || len(remoteView.Origin.People) != 0 {
		t.Fatalf("remote view leaked origin.people: %+v", remoteView.Origin)
	}
	if _, hasManifest := remoteView.Result["manifest"]; hasManifest {
		t.Fatalf("remote view leaked manifest path")
	}
	if _, hasInputs := remoteView.Result["inputs"]; hasInputs {
		t.Fatalf("remote view leaked result.inputs")
	}
	outputs, _ := remoteView.Result["outputs"].([]any)
	if len(outputs) != 1 {
		t.Fatalf("remote view expected 1 redacted output, got %v", outputs)
	}
	outObj := outputs[0].(map[string]any)
	if _, hasPath := outObj["path"]; hasPath {
		t.Fatalf("remote view leaked output path: %+v", outObj)
	}
	if outObj["name"] != "calls.vcf.gz" {
		t.Fatalf("remote view output name = %v, want calls.vcf.gz", outObj["name"])
	}

	// Detail projection respects includeInputs.
	detailLocal := loaded.Detail(nil, true)
	if detailLocal.Inputs == nil || detailLocal.OutputCount != 1 || detailLocal.WarningCount != 1 || !detailLocal.SupportsStepResume {
		t.Fatalf("unexpected local detail: %+v", detailLocal)
	}
	detailRemote := loaded.Detail(nil, false)
	if detailRemote.Inputs != nil || (detailRemote.Origin != nil && len(detailRemote.Origin.People) != 0) {
		t.Fatalf("remote detail leaked inputs or people: %+v", detailRemote)
	}
}

func TestStartupRecoveryMarksOrphanedRunningAndQueuedAsFailed(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	jobsDir := filepath.Join(stateDir, "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}

	orphanRunning := &JobRecord{
		Schema:    RecordSchema,
		ID:        "20260101-010000-aaaa01",
		Op:        "qc/coverage",
		Kind:      KindJob,
		Params:    map[string]any{},
		Status:    StatusRunning,
		Created:   "2026-01-01T01:00:00+00:00",
		Started:   ptrStr("2026-01-01T01:00:01+00:00"),
		ServerPID: 999999,
	}
	orphanQueued := &JobRecord{
		Schema:    RecordSchema,
		ID:        "20260101-010100-aaaa02",
		Op:        RemoveSourceOp,
		Kind:      KindJob,
		Params:    map[string]any{},
		Status:    StatusQueued,
		Created:   "2026-01-01T01:01:00+00:00",
		ServerPID: 999999,
	}
	doneSucceeded := &JobRecord{
		Schema:    RecordSchema,
		ID:        "20260101-010200-aaaa03",
		Op:        "qc/coverage",
		Kind:      KindJob,
		Params:    map[string]any{},
		Status:    StatusSucceeded,
		Created:   "2026-01-01T01:02:00+00:00",
		Finished:  ptrStr("2026-01-01T01:02:05+00:00"),
		ExitCode:  ptrInt(0),
		ServerPID: 999999,
	}
	legacyInterrupted := &JobRecord{
		Schema:    RecordSchema,
		ID:        "20260101-010300-aaaa04",
		Op:        "call/small",
		Kind:      KindJob,
		Params:    map[string]any{},
		Status:    StatusInterrupted,
		Created:   "2026-01-01T01:03:00+00:00",
		Finished:  ptrStr("2026-01-01T01:03:05+00:00"),
		ServerPID: 999999,
	}

	for _, rec := range []*JobRecord{orphanRunning, orphanQueued, doneSucceeded, legacyInterrupted} {
		if err := SaveRecord(jobsDir, rec); err != nil {
			t.Fatalf("save seed %s: %v", rec.ID, err)
		}
	}
	// Plant a leftover retired record + sidecar to verify crash cleanup.
	if err := os.WriteFile(filepath.Join(jobsDir, "20260101-000000-dead00.json.retired"), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, "20260101-000000-dead00.log"), []byte("stale\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: stateDir}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	recovered := mgr.RecoveredIDs()
	if len(recovered) != 2 || recovered[0] != orphanRunning.ID || recovered[1] != orphanQueued.ID {
		t.Fatalf("RecoveredIDs = %v, want [%s %s]", recovered, orphanRunning.ID, orphanQueued.ID)
	}

	// Verify orphaned running -> interrupted with server_restarted + failure advice "interrupted" + log note.
	s1, err := mgr.Get(orphanRunning.ID)
	if err != nil {
		t.Fatalf("Get orphanRunning: %v", err)
	}
	if s1.Status() != StatusInterrupted || s1.Error() == nil || s1.Error().Code == nil || *s1.Error().Code != "server_restarted" {
		t.Fatalf("unexpected recovered running job: status=%s err=%+v", s1.Status(), s1.Error())
	}
	v1 := s1.View(ViewOptions{})
	if v1.Failure == nil || v1.Failure.Reason != "interrupted" {
		t.Fatalf("expected failure advice 'interrupted', got %+v", v1.Failure)
	}
	logBytes, _, err := mgr.ReadLog(orphanRunning.ID, 50, 0)
	if err != nil || !strings.Contains(string(logBytes), "server stopped") {
		t.Fatalf("expected recovery closing note in log, got %q err=%v", string(logBytes), err)
	}

	// Verify bam/remove-source got its specialized recovery message and interrupted status.
	s2, err := mgr.Get(orphanQueued.ID)
	if err != nil {
		t.Fatalf("Get orphanQueued: %v", err)
	}
	if s2.Status() != StatusInterrupted || s2.Error() == nil || !strings.Contains(s2.Error().Message, "Source removal was interrupted") {
		t.Fatalf("unexpected recovered remove-source job: status=%s err=%+v", s2.Status(), s2.Error())
	}

	// Verify already-finished & legacy interrupted records were preserved untouched.
	s3, err := mgr.Get(doneSucceeded.ID)
	if err != nil || s3.Status() != StatusSucceeded {
		t.Fatalf("doneSucceeded altered: snap=%v err=%v", s3, err)
	}
	s4, err := mgr.Get(legacyInterrupted.ID)
	if err != nil || s4.Status() != StatusInterrupted {
		t.Fatalf("legacyInterrupted altered: snap=%v err=%v", s4, err)
	}

	// Verify retired leftovers were removed.
	if _, err := os.Stat(filepath.Join(jobsDir, "20260101-000000-dead00.json.retired")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected retired file cleaned up, stat err=%v", err)
	}
	if _, err := os.Stat(filepath.Join(jobsDir, "20260101-000000-dead00.log")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected retired log cleaned up, stat err=%v", err)
	}

	// Second manager on same dir must fail while first holds owner lock.
	if _, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: stateDir})); err == nil {
		t.Fatalf("expected second Manager on same stateDir to fail owner lock")
	}
}

func TestBoundedLogWriterAndTailReader(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	logPath := filepath.Join(dir, "test.log")

	bw, err := OpenBoundedLog(logPath, 64)
	if err != nil {
		t.Fatalf("OpenBoundedLog: %v", err)
	}
	bw.WriteLine("line 1")
	bw.WriteLine("line 2")
	bw.WriteLine(strings.Repeat("x", 200))
	bw.WriteLine("line after cap should be dropped")
	if !bw.Truncated() {
		t.Fatalf("expected BoundedLogWriter.Truncated() == true")
	}
	if err := bw.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	if runtime.GOOS != "windows" {
		info, err := os.Stat(logPath)
		if err != nil {
			t.Fatal(err)
		}
		if info.Mode().Perm() != 0o600 {
			t.Fatalf("log mode = %04o, want 0600", info.Mode().Perm())
		}
	}

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), "log output truncated at 64 bytes") {
		t.Fatalf("missing truncation marker in %q", string(raw))
	}
	if strings.Contains(string(raw), "line after cap") {
		t.Fatalf("log continued writing after cap: %q", string(raw))
	}

	// Test tail + maxBytes + CRLF normalization.
	tailPath := filepath.Join(dir, "tail.log")
	content := "alpha\r\nbeta\rgamma\ndelta\n"
	if err := os.WriteFile(tailPath, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	out, truncated, err := ReadJobLog(tailPath, 2, 0)
	if err != nil {
		t.Fatalf("ReadJobLog: %v", err)
	}
	if !truncated || string(out) != "gamma\ndelta\n" {
		t.Fatalf("ReadJobLog(tail=2) = (%q, %v), want (%q, true)", string(out), truncated, "gamma\ndelta\n")
	}
}

func TestWorkerProtocolParserHandlesMalformedAndOversizedLines(t *testing.T) {
	t.Parallel()
	leaseStr := "lease-1"
	req := WorkerRequest{
		Op:             "qc/coverage",
		WorkspaceLease: &leaseStr,
		Params:         map[string]any{"input": "/data/a.bam"},
		Debug:          true,
		Allowed:        []string{"/data"},
		LogInvocation:  true,
		Card:           ptrBool(true),
	}
	line, err := req.MarshalLine()
	if err != nil {
		t.Fatalf("MarshalLine: %v", err)
	}
	var decoded map[string]any
	if err := json.Unmarshal(line, &decoded); err != nil {
		t.Fatalf("Unmarshal request: %v", err)
	}
	for _, key := range []string{"op", "workspace_lease", "params", "conversion_evidence", "approved_download_plan", "approved_online_only", "config", "working_copy_overrides", "debug", "allowed", "log_invocation", "card"} {
		if _, exists := decoded[key]; !exists {
			t.Fatalf("WorkerRequest missing required Python key %q in %s", key, string(line))
		}
	}

	stream := strings.Join([]string{
		`not-json-at-all`,
		`{"no_event_field": 123}`,
		`{"event":"progress","stage":"s1","step":"align","fraction":0.25,"working_copy":{"bytes":1024,"idle_hours":6}}`,
		`{"event":"progress","message":"` + strings.Repeat("A", 2000) + `"}`, // oversized for maxLineBytes=512
		`{"event":"log","message":"structured log line"}`,
		`{"event":"invocation","invocation":{"argv":["wgse"],"shell":"posix","command":"wgse"}}`,
		`{"event":"result","result":{"status":"ok","exit_code":0}}`,
	}, "\n") + "\n"

	var events []WorkerEvent
	var rawLines []string
	err = ReadWorkerStream(strings.NewReader(stream), 512, func(ev WorkerEvent) {
		events = append(events, ev)
	}, func(raw string) {
		rawLines = append(rawLines, raw)
	})
	if err != nil {
		t.Fatalf("ReadWorkerStream: %v", err)
	}
	if len(events) != 4 {
		t.Fatalf("expected 4 structured events (progress, log, invocation, result), got %d: %+v", len(events), events)
	}
	if events[0].Event != "progress" || events[0].Progress.WorkingCopy == nil || events[0].Progress.WorkingCopy.Bytes != 1024 {
		t.Fatalf("unexpected first event: %+v", events[0])
	}
	if events[1].Event != "log" || events[1].LogMessage != "structured log line" {
		t.Fatalf("unexpected log event: %+v", events[1])
	}
	if events[2].Event != "invocation" || events[2].Invocation.Command != "wgse" {
		t.Fatalf("unexpected invocation event: %+v", events[2])
	}
	if events[3].Event != "result" || events[3].Result["status"] != "ok" {
		t.Fatalf("unexpected result event: %+v", events[3])
	}

	if len(rawLines) != 3 {
		t.Fatalf("expected 3 raw log lines (non-json, no-event, oversized warning), got %d: %q", len(rawLines), rawLines)
	}
	if !strings.Contains(rawLines[2], "omitted oversized worker stdout line") {
		t.Fatalf("expected oversized warning line, got %q", rawLines[2])
	}
}

func TestExecWorkerProtocolRoundTrip(t *testing.T) {
	t.Parallel()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	stateDir := t.TempDir()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Spawner: &ExecWorkerSpawner{
			Executable: exe,
			Args:       []string{"-test.run=^TestHelperWorkerProcess$"},
			Env:        append(os.Environ(), "WGSE_TEST_WORKER_MODE=roundtrip"),
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Submit(SubmitRequest{
		Op:     "qc/coverage",
		Kind:   KindJob,
		Params: map[string]any{"input": "/tmp/demo.bam"},
		Origin: &JobOrigin{Surface: "tools"},
	})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}

	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 10*time.Second)
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if finalSnap.Status() != StatusSucceeded {
		t.Fatalf("status = %s (err=%+v), want succeeded", finalSnap.Status(), finalSnap.Error())
	}
	view := finalSnap.View(ViewOptions{Full: true, IncludeInvocation: true})
	if view.Invocation == nil || view.Invocation.Command != "wgsextract qc coverage" {
		t.Fatalf("missing invocation from subprocess: %+v", view.Invocation)
	}
	if view.WorkingCopy == nil || view.WorkingCopy.Bytes != 4096 {
		t.Fatalf("missing working_copy metric from subprocess: %+v", view.WorkingCopy)
	}

	logBytes, _, err := mgr.ReadLog(snap.ID(), 100, 0)
	if err != nil {
		t.Fatalf("ReadLog: %v", err)
	}
	logText := string(logBytes)
	if !strings.Contains(logText, "helper worker stderr diagnostic line") ||
		!strings.Contains(logText, "plain non-json tool output routed to job log") {
		t.Fatalf("expected stderr + non-json stdout in job log, got:\n%s", logText)
	}
}

func TestExecWorkerCancelAndTreeKill(t *testing.T) {
	t.Parallel()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}

	t.Run("graceful_stdin_cancel", func(t *testing.T) {
		t.Parallel()
		mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
			StateDir:    t.TempDir(),
			CancelGrace: 5 * time.Second,
			Spawner: &ExecWorkerSpawner{
				Executable: exe,
				Args:       []string{"-test.run=^TestHelperWorkerProcess$"},
				Env:        append(os.Environ(), "WGSE_TEST_WORKER_MODE=graceful_cancel"),
			},
		}))
		if err != nil {
			t.Fatal(err)
		}
		defer mgr.Close(context.Background())

		snap, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob})
		if err != nil {
			t.Fatal(err)
		}
		sub, err := mgr.SubscribeJob(snap.ID(), 0)
		if err != nil {
			t.Fatal(err)
		}
		defer sub.Unsubscribe()

		// Wait until worker emits its running progress line so stdin is open and reading.
		waitForEvent(t, sub, func(ev JobEvent) bool { return ev.Type == "progress" && ev.Step == "wait" })

		cancelSnap, err := mgr.Cancel(snap.ID(), true)
		if err != nil {
			t.Fatalf("Cancel: %v", err)
		}
		if cancelSnap.Done() && cancelSnap.Status() != StatusCancelled {
			t.Fatalf("unexpected immediate status %s", cancelSnap.Status())
		}

		finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 10*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if finalSnap.Status() != StatusCancelled {
			t.Fatalf("status = %s, want cancelled", finalSnap.Status())
		}
		if finalSnap.ExitCode() == nil || *finalSnap.ExitCode() != CancelledExitCode {
			t.Fatalf("exit_code = %v, want %d", finalSnap.ExitCode(), CancelledExitCode)
		}
	})

	t.Run("stubborn_worker_killed_after_grace", func(t *testing.T) {
		t.Parallel()
		mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
			StateDir:    t.TempDir(),
			CancelGrace: 150 * time.Millisecond,
			KillGrace:   150 * time.Millisecond,
			Spawner: &ExecWorkerSpawner{
				Executable: exe,
				Args:       []string{"-test.run=^TestHelperWorkerProcess$"},
				Env:        append(os.Environ(), "WGSE_TEST_WORKER_MODE=stubborn_ignore_cancel"),
			},
		}))
		if err != nil {
			t.Fatal(err)
		}
		defer mgr.Close(context.Background())

		snap, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob})
		if err != nil {
			t.Fatal(err)
		}
		sub, err := mgr.SubscribeJob(snap.ID(), 0)
		if err != nil {
			t.Fatal(err)
		}
		defer sub.Unsubscribe()
		waitForEvent(t, sub, func(ev JobEvent) bool { return ev.Type == "progress" && ev.Step == "stuck" })

		if _, err := mgr.Cancel(snap.ID(), true); err != nil {
			t.Fatalf("Cancel: %v", err)
		}
		finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 10*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if finalSnap.Status() != StatusCancelled {
			t.Fatalf("status = %s, want cancelled after kill escalation", finalSnap.Status())
		}
	})
}

func TestManagerQueueLanesFolderOverlapAndConcurrentCancel(t *testing.T) {
	t.Parallel()
	blockCh := make(chan struct{})
	runningCh := make(chan string, 16)

	spawner := &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, req WorkerRequest, stdin io.Reader, stdout io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
				fmt.Fprintf(stdout, "{\"event\":\"progress\",\"stage\":\"running\",\"step\":%q,\"message\":\"running\"}\n", req.Op)
				runningCh <- spec.JobID

				// Read stdin in background so cancel closes immediately.
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()

				if req.Op == "info/quick" {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0, ""
				}

				select {
				case <-blockCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0, ""
				case <-cancelCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130,"error":{"kind":"cancelled","message":"stopped"}}}`)
					return 130, ""
				case <-termCh:
					return 137, "killed"
				}
			})
		},
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:     t.TempDir(),
		MaxJobs:      1,
		MaxDownloads: 2,
		CancelGrace:  time.Second,
		Spawner:      spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	outA := filepath.Join(t.TempDir(), "outA")
	outB := filepath.Join(t.TempDir(), "outB")

	// 1. First analysis job occupies analysis slot & outA.
	j1, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob, Params: map[string]any{"outdir": outA}})
	if err != nil {
		t.Fatal(err)
	}
	<-runningCh

	// 2. Second analysis job queues behind j1 with reason "analysis_slot".
	j2, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob, Params: map[string]any{"outdir": outB}})
	if err != nil {
		t.Fatal(err)
	}
	v2 := j2.View(ViewOptions{})
	if v2.Status != StatusQueued || v2.Queue == nil || v2.Queue.Reason != "analysis_slot" || v2.Queue.BlockingJob != j1.ID() {
		t.Fatalf("expected j2 queued behind j1 analysis_slot, got status=%s queue=%+v", v2.Status, v2.Queue)
	}

	// 3. Download targeting the SAME folder (outA) queues due to "output_folder".
	dlConflict, err := mgr.Submit(SubmitRequest{Op: "data/get", Kind: KindJob, Params: map[string]any{"dataset": "clinvar", "outdir": outA}})
	if err != nil {
		t.Fatal(err)
	}
	vDLConflict := dlConflict.View(ViewOptions{})
	if vDLConflict.Status != StatusQueued || vDLConflict.Queue == nil || vDLConflict.Queue.Reason != "output_folder" || vDLConflict.Queue.BlockingJob != j1.ID() {
		t.Fatalf("expected dlConflict queued on output_folder, got status=%s queue=%+v", vDLConflict.Status, vDLConflict.Queue)
	}

	// 4. Download targeting a DIFFERENT folder (outB) starts immediately on download lane!
	dlFree, err := mgr.Submit(SubmitRequest{Op: "data/get", Kind: KindJob, Params: map[string]any{"dataset": "clinvar", "outdir": outB}})
	if err != nil {
		t.Fatal(err)
	}
	if dlFree.Status() != StatusRunning {
		t.Fatalf("expected independent download to run immediately, got %s", dlFree.Status())
	}
	<-runningCh

	// 5. Query operation bypasses queue and completes immediately!
	qJob, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
	if err != nil {
		t.Fatal(err)
	}
	qDone, err := mgr.Wait(context.Background(), qJob.ID(), 5*time.Second)
	if err != nil || qDone.Status() != StatusSucceeded {
		t.Fatalf("query job failed: snap=%v err=%v", qDone, err)
	}

	// 6. Cancel queued j2 immediately -> status cancelled, exit_code 130.
	c2, err := mgr.Cancel(j2.ID(), true)
	if err != nil {
		t.Fatalf("cancel queued j2: %v", err)
	}
	if c2.Status() != StatusCancelled || c2.ExitCode() == nil || *c2.ExitCode() != CancelledExitCode {
		t.Fatalf("cancelled queued j2 = status:%s code:%v", c2.Status(), c2.ExitCode())
	}
	// Cancelling already-finished j2 strictly returns 409 finished.
	if _, err := mgr.Cancel(j2.ID(), true); err == nil {
		t.Fatalf("expected 409 finished on second cancel")
	} else if reqErr, ok := err.(*RequestError); !ok || reqErr.Status != 409 || reqErr.Code != "finished" {
		t.Fatalf("expected 409 finished, got %v", err)
	}

	// 7. Release running jobs; dlConflict should automatically pump and succeed!
	close(blockCh)
	for _, id := range []string{j1.ID(), dlFree.ID(), dlConflict.ID()} {
		done, err := mgr.Wait(context.Background(), id, 5*time.Second)
		if err != nil || done.Status() != StatusSucceeded {
			t.Fatalf("job %s did not succeed: snap=%v err=%v", id, done, err)
		}
	}

	// 8. Graceful Close rejects new submissions with 503 stopping.
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}
	if _, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery}); err == nil {
		t.Fatalf("expected 503 stopping after Close")
	} else if reqErr, ok := err.(*RequestError); !ok || reqErr.Status != 503 || reqErr.Code != "stopping" {
		t.Fatalf("expected 503 stopping, got %v", err)
	}
}

func TestEventHubFanOutSlowClientDisconnectAndKeepalive(t *testing.T) {
	t.Parallel()
	hub := NewEventHub(EventHubOptions{
		MaxHistoryPerJob: 64,
		SubscriberBuffer: 4,
	})
	defer hub.Close()

	jobID := "20260102-120000-fanout"
	hub.Publish(jobID, "call/small", JobEvent{Type: "status", Status: StatusQueued}, nil)
	hub.Publish(jobID, "call/small", JobEvent{Type: "status", Status: StatusRunning}, nil)

	// Fast subscriber drains concurrently; slow subscriber never reads -> must disconnect cleanly without blocking Publish.
	fastSub := hub.SubscribeJob(jobID, 0, nil)
	defer fastSub.Unsubscribe()
	slowSub := hub.SubscribeJob(jobID, 0, nil)
	defer slowSub.Unsubscribe()
	globalSlow := hub.SubscribeGlobal(nil)
	defer globalSlow.Unsubscribe()

	var fastReceived []JobEvent
	fastGot := make(chan int64, 64)
	fastDone := make(chan struct{})
	go func() {
		defer close(fastDone)
		for _, ev := range fastSub.Replay() {
			fastReceived = append(fastReceived, ev)
		}
		for ev := range fastSub.Events() {
			fastReceived = append(fastReceived, ev)
			fastGot <- ev.Seq
		}
	}()

	// Publish 50 progress events + terminal succeeded. Synchronize with fastSub so the test is
	// scheduler-independent while slowSub and globalSlow NEVER drain and must disconnect without blocking.
	pubDone := make(chan struct{})
	go func() {
		defer close(pubDone)
		for i := 1; i <= 50; i++ {
			frac := float64(i) / 50.0
			published := hub.Publish(jobID, "call/small", ProgressEvent(0, JobTimestamp(time.Now()), &JobProgress{
				Stage:    "calling",
				Step:     fmt.Sprintf("step-%d", i),
				Fraction: ptrFloat(frac),
			}), nil)
			<-fastGot
			_ = published
		}
		hub.Publish(jobID, "call/small", JobEvent{Type: "status", Status: StatusSucceeded}, nil)
		<-fastGot
	}()

	select {
	case <-pubDone:
	case <-time.After(3 * time.Second):
		t.Fatal("EventHub.Publish deadlocked on slow subscriber")
	}

	select {
	case <-fastDone:
	case <-time.After(3 * time.Second):
		t.Fatal("fast subscriber did not finish after terminal event")
	}

	if !slowSub.Overflowed() {
		t.Fatalf("expected slow per-job subscriber to be disconnected with Overflowed() == true")
	}
	if !globalSlow.Overflowed() {
		t.Fatalf("expected slow global subscriber to be disconnected with Overflowed() == true")
	}
	if len(fastReceived) != 53 {
		t.Fatalf("fast subscriber got %d events, want 53 (queued+running+50 progress+succeeded)", len(fastReceived))
	}
	if fastReceived[len(fastReceived)-1].Status != StatusSucceeded {
		t.Fatalf("last fast event = %+v, want succeeded", fastReceived[len(fastReceived)-1])
	}

	// Verify Last-Event-ID resume replays only events strictly after seq 51.
	resumeSub := hub.SubscribeJob(jobID, 51, nil)
	defer resumeSub.Unsubscribe()
	replay := resumeSub.Replay()
	if len(replay) != 2 || replay[0].Seq != 52 || replay[1].Seq != 53 {
		t.Fatalf("Last-Event-ID=51 replay = %+v, want seq 52 and 53", replay)
	}

	// Verify SSE writer emits keepalive comments and ends cleanly on ctx cancel.
	liveID := "20260102-120001-live00"
	hub.Publish(liveID, "call/small", JobEvent{Type: "status", Status: StatusRunning}, nil)
	liveSub := hub.SubscribeJob(liveID, 0, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Millisecond)
	defer cancel()
	rec := httptest.NewRecorder()
	_ = WriteJobSSE(ctx, rec, liveSub, SSEOptions{
		Keepalive:    30 * time.Millisecond,
		WriteTimeout: time.Second,
	})
	body := rec.Body.String()
	if !strings.Contains(body, "id: 1\nevent: status\ndata:") {
		t.Fatalf("SSE output missing status frame:\n%s", body)
	}
	if !strings.Contains(body, ": keepalive\n\n") {
		t.Fatalf("SSE output missing keepalive frame:\n%s", body)
	}
}

func TestHistoryPruningAndRemoval(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	jobsDir := filepath.Join(stateDir, "jobs")

	store, err := NewHistoryStore(jobsDir, HistoryPolicy{MinJobs: 2, MaxBytes: 1200}, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := store.Close(); err != nil {
			t.Errorf("close history store: %v", err)
		}
	})

	for i := 0; i < 5; i++ {
		id := fmt.Sprintf("20260101-00000%d-aaaaaa", i)
		rec := &JobRecord{
			Schema:   RecordSchema,
			ID:       id,
			Op:       "qc/coverage",
			Kind:     KindJob,
			Params:   map[string]any{"note": strings.Repeat("p", 120)},
			Status:   StatusSucceeded,
			Created:  fmt.Sprintf("2026-01-01T00:00:0%d+00:00", i),
			Finished: ptrStr(fmt.Sprintf("2026-01-01T00:00:0%d+00:00", i)),
			ExitCode: ptrInt(0),
		}
		if err := store.Save(rec); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(jobsDir, id+".log"), []byte(strings.Repeat("L", 300)), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := store.Save(rec); err != nil {
			t.Fatal(err)
		}
	}

	if store.Usage().Jobs != 5 {
		t.Fatalf("usage jobs = %d, want 5", store.Usage().Jobs)
	}
	pruned := store.Prune(nil)
	if pruned == 0 || store.Usage().Jobs < 2 {
		t.Fatalf("unexpected prune result: pruned=%d remaining=%d", pruned, store.Usage().Jobs)
	}
	if store.Usage().Jobs > 2 {
		// MaxBytes is tight enough to prune down to MinJobs=2.
		t.Fatalf("expected pruning down to MinJobs=2, remaining=%d bytes=%d", store.Usage().Jobs, store.Usage().Bytes)
	}

	ids := store.FinishedIDs()
	// A reader can deny log deletion on Windows. A non-empty directory
	// forces the same unlink failure on every platform until we release it.
	logPath := filepath.Join(jobsDir, ids[0]+".log")
	if err := os.Remove(logPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(logPath, 0o700); err != nil {
		t.Fatal(err)
	}
	blocker := filepath.Join(logPath, "held")
	if err := os.WriteFile(blocker, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	removed, err := store.Remove(ids)
	if err != nil {
		t.Fatalf("Remove: %v", err)
	}
	if len(removed) != 2 || store.Usage().Jobs != 0 {
		t.Fatalf("Remove got %v, remaining usage=%+v", removed, store.Usage())
	}
	retired := filepath.Join(jobsDir, ids[0]+".json.retired")
	if _, err := os.Stat(retired); err != nil {
		t.Fatalf("lost the cleanup record while the log is held: %v", err)
	}
	var conflict *RequestError
	if err := store.CheckSavedID(ids[0]); !errors.As(err, &conflict) || conflict.Code != "job_id_in_use" {
		t.Fatalf("ID reusable while log cleanup is blocked: %v", err)
	}
	if err := os.Remove(blocker); err != nil {
		t.Fatal(err)
	}
	if err := store.CheckSavedID(ids[0]); err != nil {
		t.Fatalf("ID still reserved after log release: %v", err)
	}
	for _, path := range []string{logPath, retired} {
		if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("cleanup left %s: %v", path, err)
		}
	}
}

func TestConcurrentSubmitCancelAndSSEUnderRace(t *testing.T) {
	t.Parallel()
	spawner := &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, stdin io.Reader, stdout io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				for i := 0; i < 3; i++ {
					fmt.Fprintf(stdout, "{\"event\":\"progress\",\"stage\":\"work\",\"step\":\"s%d\",\"fraction\":%.2f}\n", i, float64(i)/3.0)
					select {
					case <-cancelCh:
						fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
						return 130, ""
					case <-termCh:
						return 137, "killed"
					case <-time.After(5 * time.Millisecond):
					}
				}
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		},
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:     t.TempDir(),
		MaxJobs:      3,
		MaxDownloads: 3,
		CancelGrace:  500 * time.Millisecond,
		Spawner:      spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}

	globalSub := mgr.SubscribeGlobal(true)
	globalDone := make(chan struct{})
	go func() {
		defer close(globalDone)
		for range globalSub.Events() {
		}
	}()

	const total = 16
	var wg sync.WaitGroup
	ids := make([]string, total)
	for i := 0; i < total; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			op := "call/small"
			var params map[string]any
			if idx%3 == 0 {
				op = "data/get"
				params = map[string]any{"dataset": "clinvar"}
			}
			snap, err := mgr.Submit(SubmitRequest{Op: op, Kind: KindJob, Params: params})
			if err != nil {
				t.Errorf("submit %d: %v", idx, err)
				return
			}
			ids[idx] = snap.ID()

			// Attach a concurrent per-job subscriber.
			sub, serr := mgr.SubscribeJob(snap.ID(), 0)
			if serr == nil {
				go func() {
					defer sub.Unsubscribe()
					for range sub.Events() {
					}
				}()
			}

			if idx%4 == 0 {
				_, _ = mgr.Cancel(snap.ID(), false)
			}
			_, _ = mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
		}(i)
	}
	wg.Wait()

	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}
	<-globalDone

	for _, id := range ids {
		if id == "" {
			continue
		}
		rec, err := ReadRecord(filepath.Join(mgr.JobsDir(), id+".json"))
		if err != nil {
			t.Fatalf("missing persisted record for %s: %v", id, err)
		}
		if !rec.Done() {
			t.Fatalf("job %s not terminal on disk: %s", id, rec.Status)
		}
	}
}

func waitForEvent(t *testing.T, sub *JobSubscription, match func(JobEvent) bool) {
	t.Helper()
	for _, ev := range sub.Replay() {
		if match(ev) {
			return
		}
	}
	timer := time.NewTimer(5 * time.Second)
	defer timer.Stop()
	for {
		select {
		case ev, ok := <-sub.Events():
			if !ok {
				t.Fatal("subscription closed before matching event arrived")
			}
			if match(ev) {
				return
			}
		case <-timer.C:
			t.Fatal("timed out waiting for matching event")
		}
	}
}

func TestRecipeSelectorLibraryExamplesModes(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name   string
		op     string
		params map[string]any
		want   string
	}{
		{"list", "library/examples/list", map[string]any{}, ""},
		{"get", "library/examples/get", map[string]any{"starter": true}, ""},
		{"test-genome-status", "library/examples/list", map[string]any{"test_genome": true}, "test-genome"},
		{"test-genome-get", "library/examples/get", map[string]any{"test_genome": true}, "test-genome"},
		{"test-genome-remove", "library/examples/remove", map[string]any{"test_genome": true}, "test-genome"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := recipeSelector(tc.op, tc.params); got != tc.want {
				t.Fatalf("recipeSelector(%s, %v) = %q, want %q", tc.op, tc.params, got, tc.want)
			}
			rec := &JobRecord{
				ID:      "job-" + tc.name,
				Op:      tc.op,
				Kind:    KindJob,
				Status:  StatusSucceeded,
				Created: "2026-12-16T00:00:00+00:00",
				Params:  tc.params,
			}
			for _, pair := range []struct {
				label  string
				detail JobDetail
			}{
				{"desktop", rec.Detail(nil, true)},
				{"remote", rec.RemoteDetail(nil)},
			} {
				raw, err := json.Marshal(pair.detail)
				if err != nil {
					t.Fatalf("marshal %s JobDetail: %v", pair.label, err)
				}
				var obj map[string]any
				if err := json.Unmarshal(raw, &obj); err != nil {
					t.Fatalf("unmarshal %s JobDetail: %v", pair.label, err)
				}
				got, exists := obj["recipe_selector"]
				if tc.want == "" {
					if exists {
						t.Fatalf("%s JobDetail unexpectedly included recipe_selector=%v", pair.label, got)
					}
				} else if got != tc.want {
					t.Fatalf("%s JobDetail recipe_selector = %v, want %q", pair.label, got, tc.want)
				}
			}
		})
	}
}
