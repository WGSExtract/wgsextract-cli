package auth

import (
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// TestSynctestStreamExpiryCancelsDeterministically exercises SessionStore's
// per-stream expiry timer inside a Go testing/synctest bubble (fake clock,
// deterministic scheduling, automatic goroutine-leak detection).
func TestSynctestStreamExpiryCancelsDeterministically(t *testing.T) {
	storePath := filepath.Join(realTempDir(t), "sessions.json")
	synctest.Test(t, func(t *testing.T) {
		store := NewSessionStore(SessionStoreOptions{
			StorePath:       func() string { return storePath },
			SessionLifetime: 30 * time.Minute,
		})
		defer store.Close()

		const fp = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
		summary, _, err := store.CreateSession(fp, "synctest-agent", false)
		if err != nil {
			t.Fatalf("CreateSession: %v", err)
		}

		var cancelled atomic.Int32
		release, suppressed, ok := store.TrackStream(summary.ID, fp, func() {
			cancelled.Add(1)
		})
		if suppressed || !ok {
			t.Fatalf("TrackStream: suppressed=%v ok=%v", suppressed, ok)
		}
		defer release()

		// Advance fake clock just shy of expiry: stream must remain active.
		time.Sleep(29*time.Minute + 59*time.Second)
		synctest.Wait()
		if got := cancelled.Load(); got != 0 {
			t.Fatalf("stream cancelled early at 29m59s: count=%d", got)
		}

		// Cross the 30-minute boundary: expiry timer fires deterministically.
		time.Sleep(2 * time.Second)
		synctest.Wait()
		if got := cancelled.Load(); got != 1 {
			t.Fatalf("expected stream cancel count 1 after expiry, got %d", got)
		}
	})
}

// TestSynctestRevokeRacesWithStreamExpiryTimer races concurrent RevokeSession,
// stream release callbacks, and fake-clock expiry timers under -race to verify
// no double-cancel panics, deadlocks, or leaked timer goroutines.
func TestSynctestRevokeRacesWithStreamExpiryTimer(t *testing.T) {
	storePath := filepath.Join(realTempDir(t), "sessions.json")
	synctest.Test(t, func(t *testing.T) {
		store := NewSessionStore(SessionStoreOptions{
			StorePath:       func() string { return storePath },
			SessionLifetime: 10 * time.Second,
		})
		defer store.Close()

		const fp = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
		summary, _, err := store.CreateSession(fp, "synctest-race", false)
		if err != nil {
			t.Fatalf("CreateSession: %v", err)
		}

		const streams = 8
		cancels := make([]atomic.Int32, streams)
		releases := make([]func(), streams)
		for i := range streams {
			idx := i
			rel, suppressed, ok := store.TrackStream(summary.ID, fp, func() {
				cancels[idx].Add(1)
			})
			if suppressed || !ok {
				t.Fatalf("TrackStream[%d]: suppressed=%v ok=%v", i, suppressed, ok)
			}
			releases[i] = rel
		}

		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			time.Sleep(10 * time.Second)
			_, _ = store.RevokeSession(summary.ID)
		}()
		for i := range streams {
			if i%2 == 0 {
				rel := releases[i]
				wg.Add(1)
				go func() {
					defer wg.Done()
					time.Sleep(10 * time.Second)
					rel()
				}()
			}
		}

		time.Sleep(11 * time.Second)
		wg.Wait()
		synctest.Wait()

		for i := range streams {
			releases[i]()
			// Odd streams were never manually released before expiry/revoke,
			// so they must have been cancelled exactly once.
			if i%2 == 1 && cancels[i].Load() != 1 {
				t.Fatalf("stream[%d] cancel count = %d, want 1", i, cancels[i].Load())
			}
			if cancels[i].Load() > 1 {
				t.Fatalf("stream[%d] cancelled more than once: %d", i, cancels[i].Load())
			}
		}
	})
}

// TestSynctestRateLimitWindowExpiresDeterministically verifies per-client login
// rate-limit exhaustion and expiry over a 15-minute window in zero wall-clock time.
func TestSynctestRateLimitWindowExpiresDeterministically(t *testing.T) {
	storePath := filepath.Join(realTempDir(t), "sessions.json")
	synctest.Test(t, func(t *testing.T) {
		const window = 15 * time.Minute
		store := NewSessionStore(SessionStoreOptions{
			StorePath:         func() string { return storePath },
			MaxAttempts:       3,
			MaxGlobalAttempts: 10,
			Window:            window,
		})
		defer store.Close()

		for i := range 3 {
			fin, _, allowed := store.ReserveLoginAttempt("127.0.0.1")
			if !allowed {
				t.Fatalf("attempt %d unexpectedly rejected", i+1)
			}
			fin(LoginFailed)
		}

		_, retryAfter, allowed := store.ReserveLoginAttempt("127.0.0.1")
		if allowed || retryAfter <= 0 {
			t.Fatalf("4th attempt should be rate-limited: allowed=%v retryAfter=%d", allowed, retryAfter)
		}

		// Advance fake clock past the 15-minute window instantaneously.
		time.Sleep(window + time.Second)
		synctest.Wait()

		fin, _, allowed := store.ReserveLoginAttempt("127.0.0.1")
		if !allowed {
			t.Fatalf("attempt after rate-limit window expiry should be allowed")
		}
		fin(LoginSucceeded)
	})
}
