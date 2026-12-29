package jobs

import (
	"bytes"
	"errors"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const preflightLookupDiagnosticHelper = `
import os
import sys
import time
from pathlib import Path

from wgsextract_cli.core.issue_report import redaction
from wgsextract_cli.server import plan_helper

redaction.getpass.getuser = lambda: 'PrivateFixtureLogin'
redaction.platform.node = lambda: 'PrivateFixtureHost.example'

warm = '--serve' in sys.argv
fallback = 'fallback' in sys.argv
if warm and fallback:
    print('{}', flush=True)
    sys.exit(0)

# Exceed an OS pipe buffer before the readiness banner too.
def flood():
    print('preflight lookup: RuntimeError: oversized-prefix ' + 'x' * (256 * 1024) + ' oversized-tail',
          file=sys.stderr, flush=True)

def broken_redactor(*args, **kwargs):
    raise ValueError('private-redaction-failure')

def fail_lookup(req, _ctx, _guard):
    label = req['query']['label'][0] if warm else req['args']['label']
    if label == 'redactor-failure':
        redaction.Redactor.text = broken_redactor
        raise RuntimeError('private-original-error')
    if label == 'oversized-error':
        redaction.Redactor.text = broken_redactor
        raise RuntimeError('x' * 8192)
    if label == 'oversized-summary':
        redaction.Redactor.text = lambda self, value: 'x' * 2048
        raise RuntimeError('short')
    if label == 'multiline-error':
        raise RuntimeError('first line\nsecond line')
    Path(label + '.pid').write_text(str(os.getpid()), encoding='utf-8')
    if warm:
        while not all(Path(key + '.pid').exists() for key in ('first', 'second')):
            time.sleep(0.01)
    # Exercise daemon scrubbing independently of Python's traceback scrubbing.
    print('preflight lookup: RuntimeError: launcher detail Token: privateLauncherToken123 /private/lookup/hiddenName.bam',
          file=sys.stderr, flush=True)
    print('RuntimeError: unrelated-private-stderr', file=sys.stderr, flush=True)
    if warm:
        flood()
    raise Exception(f'{label} lookup diagnostic; sample=PrivateSurname; '
                    'login PrivateFixtureLogin on PrivateFixtureHost.example; '
                    'folder SampleFolder; filename stem AliasPerson; Token: privateLookupToken123; '
                    "path=\"/private/SampleFolder/O'Brien WGS/hiddenName.bam\"")

plan_helper._ACTION_HANDLERS[plan_helper.ACTION_LOOKUP] = fail_lookup
if warm:
    flood()
    plan_helper.run_serve_loop()
else:
    plan_helper.run_stream()
    flood()
`

func TestPreflightLookupDiagnosticsReachDaemonLog(t *testing.T) {
	python := findRepoPython(t)
	if python == "" {
		t.Skip("repo Python environment unavailable")
	}

	for _, tc := range []struct {
		mode   string
		labels []string
	}{
		{"warm", []string{"first", "second"}},
		{"fallback", []string{"fallback"}},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			logs := capturePreflightTestLog(t)

			eval := &PythonPreflightEvaluator{Timeout: 15 * time.Second, MaxConcurrent: len(tc.labels)}
			t.Cleanup(eval.Close)
			args := []string{"-c", preflightLookupDiagnosticHelper, tc.mode}
			cwd := t.TempDir()
			rt := resolvedPreflightRuntime{
				executable: python, args: args, cwd: cwd, useWarmPool: true,
				bridgeEnv: PythonBridgeEnv(nil, python),
			}
			results := make(chan error, len(tc.labels))
			for _, label := range tc.labels {
				go func() {
					const path = "/private/SampleFolder/O'Brien WGS/AliasPerson.manifest.json"
					req := preflightBridgeRequest{Action: preflightActionLookup, Name: "read_manifest"}
					if tc.mode == "warm" {
						req.Query = map[string][]string{"label": {label}, "path": {path}}
					} else {
						req.Args = map[string]any{"label": label, "path": path}
					}
					_, err := eval.invokeWithRuntime(t.Context(), req, PreflightContext{}, invokeOptions{}, &rt)
					results <- err
				}()
			}
			for range tc.labels {
				assertGenericLookupFailure(t, <-results)
			}

			wantRecords := make([]string, 0, len(tc.labels))
			seenPIDs := make(map[string]bool)
			for _, label := range tc.labels {
				source := "one-shot"
				if tc.mode == "warm" {
					pid, err := os.ReadFile(filepath.Join(cwd, label+".pid"))
					if err != nil {
						t.Fatal(err)
					}
					if seenPIDs[string(pid)] {
						t.Fatal("concurrent requests did not use distinct warm workers")
					}
					seenPIDs[string(pid)] = true
					source = "warm worker " + string(pid)
				}
				wantRecords = append(wantRecords, source+" stderr: Exception: "+label+" lookup diagnostic; sample=<sample>")
			}
			for _, want := range wantRecords {
				logs.waitFor(t, want)
			}
			eval.Close()
			got := logs.String()
			if !strings.Contains(got, "RuntimeError: launcher detail Token:[redacted] [path]") {
				t.Errorf("daemon log missing scrubbed launcher detail; got %q", got)
			}
			for _, marker := range []string{"login <user> on <host>", "folder <sample>"} {
				if !strings.Contains(got, marker) {
					t.Errorf("daemon log missing redaction marker %q; got %q", marker, got)
				}
			}
			for _, private := range []string{
				"PrivateSurname", "AliasPerson", "SampleFolder", "Brien", "PrivateFixtureLogin", "PrivateFixtureHost",
				"privateLookupToken123", "privateLauncherToken123", "/private/", "hiddenName.bam",
				"oversized-prefix", "oversized-tail", "unrelated-private-stderr",
			} {
				if strings.Contains(got, private) {
					t.Errorf("daemon log contains private or oversized text %q", private)
				}
			}
		})
	}
}

const preflightStderrLimitHelper = `
import sys

for i in range(int(sys.argv[1])):
    print(f'preflight lookup: RuntimeError: fixture diagnostic {i} ' + 'x' * 900, file=sys.stderr)
if int(sys.argv[1]) > 16:
    # The helper cannot become ready if stderr is not drained after the quota.
    print('unrelated stderr ' * 20000, file=sys.stderr, flush=True)
if '--serve' in sys.argv:
    print('{"ready":true,"protocol":1}', flush=True)
for _ in sys.stdin:
    print('{"ok":false,"error":{"status":500,"code":"internal","message":"Lookup failed."}}', flush=True)
    if '--serve' not in sys.argv:
        break
`

func TestPreflightLookupDiagnosticLimits(t *testing.T) {
	python := findRepoPython(t)
	if python == "" {
		t.Skip("repo Python environment unavailable")
	}
	for _, tc := range []struct {
		name        string
		warmRecords string
		oneShots    int
		wantRecords int
		wantNotice  string
	}{
		{"process_quota", "20", 0, 16, "further diagnostics suppressed (process quota)"},
		{"evaluator_rate", "16", 2, 32, "further diagnostics suppressed (evaluator rate limit)"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := capturePreflightTestLog(t)
			eval := &PythonPreflightEvaluator{Timeout: 15 * time.Second}
			t.Cleanup(eval.Close)
			rt := resolvedPreflightRuntime{
				executable: python, args: []string{"-c", preflightStderrLimitHelper, tc.warmRecords},
				bridgeEnv: PythonBridgeEnv(nil, python), useWarmPool: true,
			}
			req := preflightBridgeRequest{Action: preflightActionLookup, Name: "read_manifest"}
			_, err := eval.invokeWithRuntime(t.Context(), req, PreflightContext{}, invokeOptions{}, &rt)
			assertGenericLookupFailure(t, err)
			logs.waitFor(t, "fixture diagnostic 15 ")

			oneShot := rt
			oneShot.args = []string{"-c", preflightStderrLimitHelper, "16"}
			oneShot.useWarmPool = false
			for range tc.oneShots {
				_, err := eval.invokeWithRuntime(t.Context(), req, PreflightContext{}, invokeOptions{}, &oneShot)
				assertGenericLookupFailure(t, err)
			}
			logs.waitFor(t, tc.wantNotice)
			eval.Close()
			got := logs.String()
			if count := strings.Count(got, "fixture diagnostic "); count != tc.wantRecords {
				t.Errorf("got %d diagnostics, want %d", count, tc.wantRecords)
			}
			if count := strings.Count(got, "further diagnostics suppressed"); count != 1 || !strings.Contains(got, tc.wantNotice) {
				t.Errorf("got %d suppression notices, want only %q", count, tc.wantNotice)
			}
			for _, record := range strings.Split(got, "\n") {
				if strings.Contains(record, "fixture diagnostic ") {
					_, detail, ok := strings.Cut(record, " stderr: ")
					if !ok || len(detail) != 240 || !strings.HasSuffix(detail, "...") {
						t.Errorf("log detail was not capped at 240 bytes: %q", record)
					}
				}
			}
		})
	}
}

func TestPreflightLookupDiagnosticRedactionFailureAndSize(t *testing.T) {
	python := findRepoPython(t)
	if python == "" {
		t.Skip("repo Python environment unavailable")
	}
	for _, tc := range []struct{ label, want string }{
		{"redactor-failure", "RuntimeError"},
		{"oversized-error", "RuntimeError: lookup message omitted (8192 characters)"},
		{"oversized-summary", "RuntimeError: lookup message omitted (5 characters)"},
		{"multiline-error", "RuntimeError: first line second line"},
	} {
		t.Run(tc.label, func(t *testing.T) {
			logs := capturePreflightTestLog(t)
			eval := &PythonPreflightEvaluator{Timeout: 15 * time.Second}
			t.Cleanup(eval.Close)
			rt := resolvedPreflightRuntime{executable: python, args: []string{"-c", preflightLookupDiagnosticHelper, "fallback"}}
			req := preflightBridgeRequest{Action: preflightActionLookup, Name: "read_manifest", Args: map[string]any{"label": tc.label}}
			_, err := eval.invokeWithRuntime(t.Context(), req, PreflightContext{}, invokeOptions{}, &rt)
			assertGenericLookupFailure(t, err)
			got := strings.Split(strings.TrimSpace(logs.String()), "\n")
			if len(got) != 1 || !strings.HasSuffix(got[0], "one-shot stderr: "+tc.want) {
				t.Errorf("got %q, want one diagnostic ending in %q", got, tc.want)
			}
		})
	}
}

func assertGenericLookupFailure(t *testing.T, err error) {
	t.Helper()
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Status != 500 || reqErr.Code != "internal" || reqErr.Message != "Lookup failed." {
		t.Fatalf("expected generic lookup failure, got %v", err)
	}
}

func capturePreflightTestLog(t *testing.T) *preflightTestLog {
	t.Helper()
	logs := &preflightTestLog{}
	oldWriter := log.Writer()
	log.SetOutput(logs)
	t.Cleanup(func() { log.SetOutput(oldWriter) })
	return logs
}

func (l *preflightTestLog) waitFor(t *testing.T, want string) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for !strings.Contains(l.String(), want) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if !strings.Contains(l.String(), want) {
		t.Errorf("daemon log missing %q", want)
	}
}

// Warm workers write to the daemon logger asynchronously.
type preflightTestLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *preflightTestLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *preflightTestLog) String() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.String()
}
