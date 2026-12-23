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

func TestExtractLogErrorSummaryTracebackAndDaemonMarkers(t *testing.T) {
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
		"WGS Extract: log output truncated at 16777216 bytes.",
		"2026-12-15T00:00:01+00:00 WGS Extract: The worker exited (1) without a result; its log has details.",
		"2026-12-15T00:00:02Z WGS Extract: Failed (exit 1): The worker exited (1) without a result; its log has details.",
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

func TestExtractLogErrorSummarySkipsBoilerplateAndArbitraryNonErrorLines(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "boilerplate.log")
	content := strings.Join([]string{
		"Job: 20261215-000000-abcdef",
		"Operation: reads/sort",
		"Origin: person",
		"Library context: Ada",
		"Input: /allowed/sample.bam",
		"Command: wgsextract reads sort --input /allowed/sample.bam",
		"API_TOKEN=secret123",
		"loaded /private/person/sample.bam",
		"Traceback (most recent call last):",
		`  File "/app/worker.py", line 10, in main`,
		"    ~~~~~~~~~^^^^^^",
		"WGS Extract: log output truncated at 16777216 bytes.",
		"2026-12-15T00:00:01+00:00 WGS Extract: Failed (exit 1): The worker exited (1) without a result; its log has details.",
	}, "\n")
	if err := os.WriteFile(logPath, []byte(content), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	if got := ExtractLogErrorSummary(logPath); got != "" {
		t.Fatalf("expected empty summary for boilerplate/non-error log, got %q", got)
	}
}

func TestExtractLogErrorSummaryScrubsPrivatePathsAndSecrets(t *testing.T) {
	cases := []struct {
		name      string
		line      string
		wantHas   string
		forbidAll []string
	}{
		{
			name:      "posix quoted path with spaces in PermissionError",
			line:      "PermissionError: [Errno 13] Permission denied: '/data/Case Files/sample.bam'",
			wantHas:   "PermissionError: [Errno 13] Permission denied: '[path]'",
			forbidAll: []string{"/data", "Case Files", "sample.bam"},
		},
		{
			name:      "windows drive and UNC paths",
			line:      `OSError: cannot copy "C:\example\Case Files\sample.bam" to \\server\genomics\out.cram`,
			wantHas:   `OSError: cannot copy "[path]" to [path]`,
			forbidAll: []string{"example", "Case Files", "sample.bam", "server", "out.cram"},
		},
		{
			name:      "complete URL including comma in userinfo and short Authorization Bearer redacted",
			line:      "RuntimeError: request failed Authorization: Bearer abc123 API_TOKEN=secret123 https://user:pass@host/path?token=1 https://alice:p,ss@example.test/report",
			wantHas:   "RuntimeError: request failed [redacted] API_TOKEN=[redacted] [url] [url]",
			forbidAll: []string{"abc123", "secret123", "user", "pass", "host/path", "token=1", "alice", "p,ss", "example.test", "/report"},
		},
		{
			name:      "CSI colon-form and OSC ANSI escapes stripped",
			line:      "\x1b]0;Window Title\x07\x1b[38:2:255:0:0mImportError:\x1b[0m \x1b]8;;https://example.test\x1b\\libhts.so.3\x1b]8;;\x1b\\: cannot open shared object file",
			wantHas:   "ImportError: libhts.so.3: cannot open shared object file",
			forbidAll: []string{"Window Title", "\x1b", "38:2"},
		},
		{
			name:      "unrecognized Authorization schemes Negotiate and Digest redacted",
			line:      `RuntimeError: auth failed Authorization: Negotiate abc123`,
			wantHas:   "RuntimeError: auth failed Authorization:[redacted]",
			forbidAll: []string{"Negotiate", "abc123"},
		},
		{
			name:      "multi-field Authorization Digest redacted",
			line:      `RuntimeError: rejected Authorization: Digest username="alice", realm="api", response="deadbeef"`,
			wantHas:   "RuntimeError: rejected Authorization:[redacted]",
			forbidAll: []string{"Digest", "alice", "realm", "deadbeef"},
		},
		{
			name:      "punctuation-bearing unquoted secrets redacted completely",
			line:      "RuntimeError: password=,swordfish API_TOKEN=abc,def;ghi)jkl]",
			wantHas:   "RuntimeError: password=[redacted] API_TOKEN=[redacted]",
			forbidAll: []string{"swordfish", "abc", "def", "ghi", "jkl"},
		},
		{
			name:      "unquoted posix path with spaces redacted completely",
			line:      "RuntimeError: cannot open /data/Case Files/Alice Jones.bam",
			wantHas:   "RuntimeError: cannot open [path]",
			forbidAll: []string{"/data", "Case", "Files", "Alice", "Jones.bam"},
		},
		{
			name:      "unquoted windows path with spaces redacted completely",
			line:      `OSError: cannot open C:\example\Alice Jones\Case Files\sample.bam`,
			wantHas:   "OSError: cannot open [path]",
			forbidAll: []string{"example", "Alice", "Jones", "Case", "Files", "sample.bam"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			logPath := filepath.Join(dir, "case.log")
			if err := os.WriteFile(logPath, []byte(tc.line+"\n"), 0o600); err != nil {
				t.Fatalf("write log: %v", err)
			}
			got := ExtractLogErrorSummary(logPath)
			if got != tc.wantHas {
				t.Fatalf("ExtractLogErrorSummary = %q, want %q", got, tc.wantHas)
			}
			for _, forbidden := range tc.forbidAll {
				if strings.Contains(got, forbidden) {
					t.Fatalf("summary leaked forbidden substring %q: %q", forbidden, got)
				}
			}
		})
	}
}

func TestExtractLogErrorSummaryBoundedTailAndLineLength(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "large.log")

	// Exceed 16 KiB tail window with multibyte UTF-8 characters and ANSI escapes.
	var sb strings.Builder
	sb.WriteString("Job: 20261215-000000-large1\n")
	sb.WriteString("RuntimeError: Earlier error outside tail window\n")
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

func TestExtractLogErrorSummaryDiscardsSingleOverlongLineWhenSeekingMidFile(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "single-huge-line.log")
	payload := "RuntimeError: " + strings.Repeat("x", maxLogErrorSummaryReadBytes+2048)
	if err := os.WriteFile(logPath, []byte(payload), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}
	if got := ExtractLogErrorSummary(logPath); got != "" {
		t.Fatalf("expected empty summary when mid-file tail has no newline boundary, got %q", got)
	}
}

func TestExtractLogErrorSummaryRefusesSymlink(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("symlink creation requires elevated privilege on Windows")
	}
	dir := t.TempDir()
	outside := filepath.Join(t.TempDir(), "secret.txt")
	if err := os.WriteFile(outside, []byte("RuntimeError: SECRET_TOKEN=should-not-leak\n"), 0o600); err != nil {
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

func TestManagerUnexpectedExitEnrichesAndRedactsErrorFromLogTail(t *testing.T) {
	dir := t.TempDir()
	spawner := &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, req WorkerRequest, _ io.Reader, _ io.Writer, stderr io.Writer, _ <-chan struct{}) (int, string) {
				switch req.Op {
				case "info/silent-crash":
					return 1, ""
				case "info/secret-crash":
					fmt.Fprintln(stderr, "PermissionError: '/data/Case Files/sample.bam' Authorization: Bearer abc123 https://alice:p,ss@example.test/report")
					return 1, ""
				case "info/raw-env-crash":
					fmt.Fprintln(stderr, "API_TOKEN=secret123")
					return 1, ""
				default:
					fmt.Fprintln(stderr, "Traceback (most recent call last):")
					fmt.Fprintln(stderr, `  File "/pkg/worker.py", line 42, in _run`)
					fmt.Fprintln(stderr, "ImportError: libhts.so.3: cannot open shared object file")
					return 1, ""
				}
			})
		},
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:          dir,
		Spawner:           spawner,
		DesktopDataDir:    filepath.Join(dir, "desktop"),
		ServerActivityDir: filepath.Join(dir, "activity"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	// 1. Safe recognized exception enriches JobError.Message.
	snap, err := mgr.Submit(SubmitRequest{Op: "info/import-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit import-crash: %v", err)
	}
	gotSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait import-crash: %v", err)
	}
	rec := gotSnap.Record()
	wantSubstr := "The worker exited (1) without a result; its log has details. Last log line: ImportError: libhts.so.3: cannot open shared object file"
	if rec.Status != StatusFailed || rec.Error == nil || rec.Error.Message != wantSubstr {
		t.Fatalf("enriched error = %+v, want %q", rec.Error, wantSubstr)
	}

	// 2. Quoted path with spaces, short Authorization Bearer, and full URL with comma userinfo are scrubbed
	// in both the in-memory snapshot and the persisted history record on disk.
	snapSecret, err := mgr.Submit(SubmitRequest{Op: "info/secret-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit secret-crash: %v", err)
	}
	secretSnap, err := mgr.Wait(context.Background(), snapSecret.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait secret-crash: %v", err)
	}
	persisted, err := mgr.history.Get(snapSecret.ID())
	if err != nil || persisted == nil || persisted.Error == nil {
		t.Fatalf("mgr.history.Get(%s) = (%+v, %v), want persisted error", snapSecret.ID(), persisted, err)
	}
	for label, msg := range map[string]string{
		"snapshot":  secretSnap.Record().Error.Message,
		"persisted": persisted.Error.Message,
	} {
		for _, forbidden := range []string{"/data", "Case Files", "sample.bam", "abc123", "alice", "p,ss", "example.test", "/report"} {
			if strings.Contains(msg, forbidden) {
				t.Fatalf("%s JobError.Message leaked %q: %q", label, forbidden, msg)
			}
		}
		if !strings.Contains(msg, "PermissionError: '[path]' [redacted] [url]") {
			t.Fatalf("%s expected scrubbed PermissionError summary, got %q", label, msg)
		}
	}

	// 3. Raw non-exception secret line is NOT promoted at all.
	snapRaw, err := mgr.Submit(SubmitRequest{Op: "info/raw-env-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit raw-env-crash: %v", err)
	}
	rawSnap, err := mgr.Wait(context.Background(), snapRaw.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait raw-env-crash: %v", err)
	}
	_, wantBase := UnexpectedExitMessage(1, "")
	if rawSnap.Record().Error == nil || rawSnap.Record().Error.Message != wantBase {
		t.Fatalf("raw env crash message = %+v, want %q", rawSnap.Record().Error, wantBase)
	}

	// 4. Crash with only daemon log headers keeps exact base UnexpectedExitMessage.
	snapSilent, err := mgr.Submit(SubmitRequest{Op: "info/silent-crash", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit silent-crash: %v", err)
	}
	silentSnap, err := mgr.Wait(context.Background(), snapSilent.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait silent-crash: %v", err)
	}
	if silentSnap.Record().Error == nil || silentSnap.Record().Error.Message != wantBase {
		t.Fatalf("silent crash message = %+v, want %q", silentSnap.Record().Error, wantBase)
	}
}
