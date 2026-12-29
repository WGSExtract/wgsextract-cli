package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func newSuggestTestServer(t *testing.T, libOpts library.Options) (*Server, *library.Service) {
	t.Helper()
	lib := library.NewService(libOpts)
	t.Cleanup(func() { _ = lib.Close() })

	srv, err := New(Config{
		APIToken:      testDesktopToken,
		NativeLibrary: lib,
		PreflightEvaluator: &jobs.PythonPreflightEvaluator{
			Executable: "/nonexistent/python-must-not-run",
		},
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	srv.SetListenPort(8765)
	checkWorkspaceDrainedAtCleanup(t, srv)
	t.Cleanup(func() { _ = srv.Close() })
	return srv, lib
}

func newLoopbackSuggestReq(method, target string, body []byte) *http.Request {
	var r *http.Request
	if body != nil {
		r = httptest.NewRequest(method, target, bytes.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
	} else {
		r = httptest.NewRequest(method, target, nil)
	}
	r.Host = "127.0.0.1:8765"
	r.RemoteAddr = "127.0.0.1:43210"
	r.Header.Set(auth.APITokenHeader, testDesktopToken)
	return r
}

// Regression test for Astra Finding 4 (P1): a pre-cancelled comparison ID
// (DELETE /v1/library/suggest?id=<uuid> before POST /v1/library/suggest) MUST return
// reason="cancelled" immediately without running the library preview scan.
func TestNativeLibrarySuggestPreCancelledDoesNotScan(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	aliceDir := filepath.Join(root, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var scanCalls atomic.Int32
	srv, lib := newSuggestTestServer(t, library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(t.TempDir(), "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			scanCalls.Add(1)
			return false, nil
		},
	})

	compID := "11111111-1111-4111-8111-111111111111"

	// 1. Pre-cancel comparison ID via DELETE /v1/library/suggest?id=...
	delReq := newLoopbackSuggestReq(http.MethodDelete, "/v1/library/suggest?id="+compID, nil)
	delRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(delRec, delReq)
	if delRec.Code != http.StatusOK {
		t.Fatalf("DELETE /v1/library/suggest: got %d %s", delRec.Code, delRec.Body.String())
	}

	// 2. Submit POST /v1/library/suggest with the already-cancelled ID.
	payload, _ := json.Marshal(map[string]any{
		"root": library.PathID(root),
		"path": "Alice/alice.vcf",
		"id":   compID,
	})
	postReq := newLoopbackSuggestReq(http.MethodPost, "/v1/library/suggest", payload)
	postRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(postRec, postReq)

	if postRec.Code != http.StatusOK {
		t.Fatalf("POST /v1/library/suggest pre-cancelled: got %d %s", postRec.Code, postRec.Body.String())
	}
	var report map[string]any
	if err := json.Unmarshal(postRec.Body.Bytes(), &report); err != nil {
		t.Fatalf("decode suggest response: %v", err)
	}
	if report["status"] != "insufficient_data" || report["reason"] != "cancelled" || report["incomplete"] != true {
		t.Fatalf("unexpected pre-cancelled report: %+v", report)
	}
	if got := scanCalls.Load(); got != 0 {
		t.Fatalf("pre-cancelled suggest request must not scan library files, got %d inspections", got)
	}
	stats := lib.Stats()
	if stats.SnapshotHits != 0 || stats.SnapshotMisses != 0 || stats.HeaderCacheMisses != 0 {
		t.Fatalf("pre-cancelled suggest request must not touch snapshot/header caches: %+v", stats)
	}
}

// Regression test for Astra Finding 4 (P1): an already-cancelled HTTP request context
// MUST NOT execute the library preview scan.
func TestNativeLibrarySuggestAlreadyCancelledRequestContextDoesNotScan(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	aliceDir := filepath.Join(root, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var scanCalls atomic.Int32
	srv, _ := newSuggestTestServer(t, library.Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(t.TempDir(), "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			scanCalls.Add(1)
			return false, nil
		},
	})

	payload, _ := json.Marshal(map[string]any{
		"root": library.PathID(root),
		"path": "Alice/alice.vcf",
		"id":   "22222222-2222-4222-8222-222222222222",
	})
	reqCtx, cancel := context.WithCancel(context.Background())
	cancel()
	postReq := newLoopbackSuggestReq(http.MethodPost, "/v1/library/suggest", payload).WithContext(reqCtx)
	postRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(postRec, postReq)

	if got := scanCalls.Load(); got != 0 {
		t.Fatalf("already-cancelled request context must not scan library files, got %d inspections", got)
	}
}

// Regression test for Astra Finding 4 (P1): mid-scan cancellation via DELETE /v1/library/suggest
// and the comparison slot deadline MUST cancel the in-progress preview scan and return
// the documented interrupted report without spawning Python.
func TestNativeLibrarySuggestCancellationAndDeadlineCoverPreviewScan(t *testing.T) {
	t.Run("MidScanCancel", func(t *testing.T) {
		t.Parallel()
		root := realServerTempDir(t)
		aliceDir := filepath.Join(root, "Alice")
		if err := os.MkdirAll(aliceDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		enteredScan := make(chan struct{}, 1)
		releaseScan := make(chan struct{})
		var releaseOnce sync.Once
		release := func() { releaseOnce.Do(func() { close(releaseScan) }) }
		defer release()
		srv, _ := newSuggestTestServer(t, library.Options{
			AllowedRoots: []string{root},
			RegistryPath: filepath.Join(realServerTempDir(t), "library.json"),
			IsOnlineOnlyPath: func(ctx context.Context, _ string) (bool, error) {
				select {
				case enteredScan <- struct{}{}:
				default:
				}
				<-ctx.Done()
				<-releaseScan
				return false, ctx.Err()
			},
		})
		var stopCalls atomic.Int32
		srv.cfg.JobServerLifecycle = &JobServerLifecycle{Stop: func(context.Context) error {
			stopCalls.Add(1)
			return nil
		}}
		cfgPath := filepath.Join(realServerTempDir(t), "config.toml")
		if err := os.WriteFile(cfgPath, []byte("[server]\nallowed_paths = []\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		ws := acquireTestWorkspace(t, srv).mustSnapshot()

		compID := "33333333-3333-4333-8333-333333333333"
		payload, _ := json.Marshal(map[string]any{
			"root": library.PathID(root),
			"path": "Alice/alice.vcf",
			"id":   compID,
		})
		postRec := httptest.NewRecorder()
		done := make(chan struct{})
		go func() {
			defer close(done)
			postReq := newLoopbackSuggestReq(http.MethodPost, "/v1/library/suggest", payload)
			srv.Handler().ServeHTTP(postRec, postReq)
		}()
		defer func() {
			srv.comparisonSlot.Cancel(compID)
			release()
			<-done
		}()

		select {
		case <-enteredScan:
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for preview scan to begin")
		}

		// A comparison has no job summary for the idle check to see. Its admission
		// lease must exclude restart until even a cancelled preview has drained.
		select {
		case ws.admissionGate <- struct{}{}:
			<-ws.admissionGate
			t.Fatal("restart admission gate is free during library comparison")
		default:
		}
		restartCtx, cancelRestart := context.WithCancel(context.Background())
		cancelRestart()
		if got := srv.applyAllowedRoots(restartCtx, ws.generation, cfgPath); got != "deferred" {
			t.Fatalf("restart during comparison = %q, want deferred", got)
		}
		if stopCalls.Load() != 0 {
			t.Fatal("restart stopped upstream before comparison drained")
		}

		delReq := newLoopbackSuggestReq(http.MethodDelete, "/v1/library/suggest?id="+compID, nil)
		delRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(delRec, delReq)
		if delRec.Code != http.StatusOK {
			t.Fatalf("DELETE /v1/library/suggest: got %d %s", delRec.Code, delRec.Body.String())
		}

		select {
		case ws.admissionGate <- struct{}{}:
			<-ws.admissionGate
			t.Fatal("cancelling comparison released admission before preview drained")
		default:
		}
		release()
		select {
		case <-done:
		case <-time.After(3 * time.Second):
			t.Fatal("POST /v1/library/suggest did not abort preview scan on DELETE cancellation")
		}
		if got := srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath); got != "applied" || stopCalls.Load() != 1 {
			t.Fatalf("restart after comparison drained = %q, stop calls = %d", got, stopCalls.Load())
		}

		if postRec.Code != http.StatusOK {
			t.Fatalf("expected 200 interrupted report, got %d %s", postRec.Code, postRec.Body.String())
		}
		var report map[string]any
		if err := json.Unmarshal(postRec.Body.Bytes(), &report); err != nil {
			t.Fatalf("decode report: %v", err)
		}
		if report["status"] != "insufficient_data" || report["reason"] != "cancelled" || report["incomplete"] != true {
			t.Fatalf("unexpected mid-scan cancel report: %+v", report)
		}
	})

	t.Run("SlotDeadlineCoversScan", func(t *testing.T) {
		t.Parallel()
		root := realServerTempDir(t)
		aliceDir := filepath.Join(root, "Alice")
		if err := os.MkdirAll(aliceDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		srv, _ := newSuggestTestServer(t, library.Options{
			AllowedRoots: []string{root},
			RegistryPath: filepath.Join(realServerTempDir(t), "library.json"),
			IsOnlineOnlyPath: func(ctx context.Context, _ string) (bool, error) {
				<-ctx.Done()
				return false, ctx.Err()
			},
		})
		srv.comparisonSlot.timeLimit = 40 * time.Millisecond

		payload, _ := json.Marshal(map[string]any{
			"root": library.PathID(root),
			"path": "Alice/alice.vcf",
			"id":   "44444444-4444-4444-8444-444444444444",
		})
		postReq := newLoopbackSuggestReq(http.MethodPost, "/v1/library/suggest", payload)
		postRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(postRec, postReq)

		if postRec.Code != http.StatusOK {
			t.Fatalf("expected 200 time_limit report, got %d %s", postRec.Code, postRec.Body.String())
		}
		var report map[string]any
		if err := json.Unmarshal(postRec.Body.Bytes(), &report); err != nil {
			t.Fatalf("decode report: %v", err)
		}
		if report["status"] != "insufficient_data" || report["reason"] != "time_limit" || report["incomplete"] != true {
			t.Fatalf("unexpected deadline report: %+v", report)
		}
	})
}
