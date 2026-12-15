package jobs

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func TestExtractLogErrorSummaryTracebackAndBoilerplate(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "job-1.log")
	content := strings.Join([]string{
		"Job: 20261215-000000-abcdef",
		"Operation: reads/sort",
		"Origin: tools",
		"Command: wgsextract reads sort",
		"Traceback (most recent call last):",
		`  File "/app/worker.py", line 85, in _run`,
		`    params = params_from_json(op, request["params"])`,
		"    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^",
		"wgsextract_cli.server.request_errors.RequestError: Missing required parameter(s): input.",
		"2026-12-15T00:00:01Z WGS Extract: The worker exited (1) without a result; its log has details.",
		"",
	}, "\n")
	if err := os.WriteFile(logPath, []byte(content), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	got := ExtractLogErrorSummary(logPath)
	want := "wgsextract_cli.server.request_errors.RequestError: Missing required parameter(s): input."
	if got != want {
		t.Fatalf("ExtractLogErrorSummary = %q, want %q", got, want)
	}
}

func TestExtractLogErrorSummarySkipsBoilerplateOnly(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "boilerplate.log")
	content := strings.Join([]string{
		"Job: 20261215-000000-abcdef",
		"Operation: reads/sort",
		"Origin: person",
		"Library context: Ada",
		"Input: /allowed/sample.bam",
		"Command: wgsextract reads sort --input /allowed/sample.bam",
		"Traceback (most recent call last):",
		`  File "/app/worker.py", line 10, in main`,
		"    ~~~~~~~~~^^^^^^",
		"WGS Extract: The worker exited (1) without a result; its log has details.",
		"2026-12-15T00:00:01Z WGS Extract: Failed (exit 1): The worker exited (1) without a result; its log has details.",
	}, "\n")
	if err := os.WriteFile(logPath, []byte(content), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	if got := ExtractLogErrorSummary(logPath); got != "" {
		t.Fatalf("expected empty summary for boilerplate-only log, got %q", got)
	}
}

func TestExtractLogErrorSummaryBoundedTailAndLineLength(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "large.log")

	// Exceed 16 KiB tail window with multibyte UTF-8 characters and ANSI escapes.
	var sb strings.Builder
	sb.WriteString("Job: 20261215-000000-large1\n")
	sb.WriteString("Earlier error that must be outside tail window\n")
	for i := 0; i < 600; i++ {
		sb.WriteString("🧬 progress line filler padding 012345678901234567890123456789\n")
	}
	longErr := "\x1b[31mFatalError:\x1b[0m " + strings.Repeat("é", 200)
	sb.WriteString(longErr + "\n")

	if err := os.WriteFile(logPath, []byte(sb.String()), 0o600); err != nil {
		t.Fatalf("write large log: %v", err)
	}

	got := ExtractLogErrorSummary(logPath)
	if !strings.HasPrefix(got, "FatalError: ") {
		t.Fatalf("expected ANSI-stripped FatalError prefix, got %q", got)
	}
	if !strings.HasSuffix(got, "...") {
		t.Fatalf("expected truncated summary ending with ..., got %q", got)
	}
	if len(got) > maxLogErrorSummaryBytes {
		t.Fatalf("summary exceeded byte bound: len=%d > %d", len(got), maxLogErrorSummaryBytes)
	}
	if !utf8.ValidString(got) {
		t.Fatalf("summary is not valid UTF-8: %q", got)
	}
}

func TestExtractLogErrorSummaryRefusesSymlink(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("symlink creation requires elevated privilege on Windows")
	}
	dir := t.TempDir()
	outside := filepath.Join(t.TempDir(), "secret.txt")
	if err := os.WriteFile(outside, []byte("SECRET_TOKEN=should-not-leak\n"), 0o600); err != nil {
		t.Fatalf("write outside file: %v", err)
	}
	linkPath := filepath.Join(dir, "evil.log")
	if err := os.Symlink(outside, linkPath); err != nil {
		t.Fatalf("symlink: %v", err)
	}

	if got := ExtractLogErrorSummary(linkPath); got != "" {
		t.Fatalf("expected empty summary for symlinked log, got %q", got)
	}
}

func TestManagerUnexpectedExitEnrichesErrorFromLogTail(t *testing.T) {
	dir := t.TempDir()
	spawner := &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, req WorkerRequest, _ io.Reader, _ io.Writer, stderr io.Writer, _ <-chan struct{}) (int, string) {
				if req.Op == "info/silent-crash" {
					return 1, ""
				}
				fmt.Fprintln(stderr, "Traceback (most recent call last):")
				fmt.Fprintln(stderr, `  File "/pkg/worker.py", line 42, in _run`)
				fmt.Fprintln(stderr, "ImportError: libhts.so.3: cannot open shared object file")
				return 1, ""
			})
		},
	}

	mgr, err := NewManager(ManagerOptions{
		StateDir:          dir,
		Spawner:           spawner,
		DesktopDataDir:    filepath.Join(dir, "desktop"),
		ServerActivityDir: filepath.Join(dir, "activity"),
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	// 1. Crash with stderr error line enriches JobError.Message.
	snap, err := mgr.Submit(SubmitRequest{Op: "info/import-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit import-crash: %v", err)
	}
	gotSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait import-crash: %v", err)
	}
	rec := gotSnap.Record()
	if rec.Status != StatusFailed || rec.Error == nil {
		t.Fatalf("expected failed record with error, got status=%s err=%+v", rec.Status, rec.Error)
	}
	wantSubstr := "The worker exited (1) without a result; its log has details. Last log line: ImportError: libhts.so.3: cannot open shared object file"
	if rec.Error.Message != wantSubstr {
		t.Fatalf("enriched error message = %q, want %q", rec.Error.Message, wantSubstr)
	}

	// 2. Crash with only daemon log headers keeps exact base UnexpectedExitMessage.
	snapSilent, err := mgr.Submit(SubmitRequest{Op: "info/silent-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit silent-crash: %v", err)
	}
	silentSnap, err := mgr.Wait(context.Background(), snapSilent.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait silent-crash: %v", err)
	}
	silentRec := silentSnap.Record()
	_, wantBase := UnexpectedExitMessage(1, "")
	if silentRec.Error == nil || silentRec.Error.Message != wantBase {
		t.Fatalf("silent crash message = %+v, want %q", silentRec.Error, wantBase)
	}
}
