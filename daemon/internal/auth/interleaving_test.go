package auth

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func realTempDir(tb testing.TB) string {
	tb.Helper()
	d := tb.TempDir()
	if real, err := filepath.EvalSymlinks(d); err == nil {
		return real
	}
	return d
}

// TestInterleavingConfinedFileLockStaleReclamationAndMutualExclusion plants a stale
// dead-PID lock file and races N goroutines through WithConfinedFileLock to perform
// read-modify-write increments, proving strict mutual exclusion (maxActive == 1),
// zero lost updates, and complete cleanup of lock and reclaim guard files.
func TestInterleavingConfinedFileLockStaleReclamationAndMutualExclusion(t *testing.T) {
	dir := realTempDir(t)
	target := filepath.Join(dir, "catalog.toml")
	if err := os.WriteFile(target, []byte("0\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	host, _ := os.Hostname()
	staleRec := lockOwnerRecord{
		PID:   999999999,
		Host:  host,
		Token: "deadbeefdeadbeefdeadbeefdeadbeef",
	}
	if id := currentProcessIdentity(); id != nil {
		if id.HasMachineID {
			mid := id.MachineID
			staleRec.MachineID = &mid
		}
		ns := id.PIDNamespace
		staleRec.PIDNamespace = &ns
	}
	staleRaw, err := json.Marshal(staleRec)
	if err != nil {
		t.Fatal(err)
	}
	lockPath := filepath.Join(dir, ".catalog.toml.lock")
	if err := os.WriteFile(lockPath, staleRaw, 0o600); err != nil {
		t.Fatal(err)
	}

	const writers = 6
	start := make(chan struct{})
	var activeInCS atomic.Int32
	var maxInCS atomic.Int32
	errs := make([]error, writers)
	var wg sync.WaitGroup

	noOnline := func(context.Context, string) (bool, error) { return false, nil }

	for i := range writers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			dirFD, derr := confined.OpenDirNoFollow(dir)
			if derr != nil {
				errs[idx] = derr
				return
			}
			defer dirFD.Close()

			<-start
			errs[idx] = WithConfinedFileLockTimeout(context.Background(), dirFD, "catalog.toml", 5*time.Second, noOnline, func() error {
				cur := activeInCS.Add(1)
				for {
					prev := maxInCS.Load()
					if cur <= prev || maxInCS.CompareAndSwap(prev, cur) {
						break
					}
				}
				defer activeInCS.Add(-1)

				raw, rerr := os.ReadFile(target)
				if rerr != nil {
					return rerr
				}
				n, perr := strconv.Atoi(strings.TrimSpace(string(raw)))
				if perr != nil {
					return perr
				}
				return confined.WriteFileAtomicInDir(dirFD, "catalog.toml", []byte(strconv.Itoa(n+1)+"\n"), 0o600)
			})
		}(i)
	}
	close(start)
	wg.Wait()

	for i, werr := range errs {
		if werr != nil {
			t.Fatalf("writer %d failed: %v", i, werr)
		}
	}
	if maxInCS.Load() != 1 {
		t.Fatalf("expected strict mutual exclusion (maxInCS=1), got %d", maxInCS.Load())
	}
	raw, err := os.ReadFile(target)
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(raw)); got != strconv.Itoa(writers) {
		t.Fatalf("lost update under confined file lock: got %q, want %d", got, writers)
	}
	for _, leftover := range []string{lockPath, lockPath + ".reclaim"} {
		if _, err := os.Lstat(leftover); !os.IsNotExist(err) {
			t.Fatalf("expected lock artifact %s cleaned up, stat err=%v", leftover, err)
		}
	}
}

// TestInterleavingLiveSamePIDLockNeverReclaimedByContender verifies that while a live
// goroutine holds a confined lock in the same process, a contender actually observes the
// held lock and runs its reclamation check without stealing it, entering the critical
// section strictly after the holder releases.
func TestInterleavingLiveSamePIDLockNeverReclaimedByContender(t *testing.T) {
	dir := realTempDir(t)
	noOnline := func(context.Context, string) (bool, error) { return false, nil }

	holderFD, err := confined.OpenDirNoFollow(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer holderFD.Close()

	contenderFD, err := confined.OpenDirNoFollow(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer contenderFD.Close()

	holderEntered := make(chan struct{})
	releaseHolder := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseHolder) }) }
	t.Cleanup(release)

	holderDone := make(chan error, 1)
	go func() {
		holderDone <- WithConfinedFileLockTimeout(context.Background(), holderFD, "state.json", 5*time.Second, noOnline, func() error {
			close(holderEntered)
			<-releaseHolder
			return nil
		})
	}()
	select {
	case <-holderEntered:
	case herr := <-holderDone:
		t.Fatalf("holder exited before acquiring lock: %v", herr)
	}

	lockPath := filepath.Join(dir, ".state.json.lock")
	beforeBytes, err := os.ReadFile(lockPath)
	if err != nil {
		t.Fatalf("read active lock: %v", err)
	}

	// Direct reclamation attempt must NOT unlink the live same-PID holder's lock.
	if err := reclaimConfinedLockIfAbandoned(context.Background(), contenderFD, ".state.json.lock", noOnline); err != nil {
		t.Fatalf("reclaimConfinedLockIfAbandoned: %v", err)
	}
	afterBytes, err := os.ReadFile(lockPath)
	if err != nil {
		t.Fatalf("active lock was wrongly removed by reclamation: %v", err)
	}
	if string(afterBytes) != string(beforeBytes) {
		t.Fatalf("active lock content changed during live hold: got %q want %q", afterBytes, beforeBytes)
	}

	// Force the contender goroutine to genuinely observe the held lock and inspect it inside
	// WithConfinedFileLockTimeout's reclamation path BEFORE we release the holder.
	contenderObservedHeldLock := make(chan struct{})
	var observedOnce sync.Once
	contenderIsOnlineOnly := func(_ context.Context, path string) (bool, error) {
		if filepath.Base(path) == ".state.json.lock" {
			observedOnce.Do(func() { close(contenderObservedHeldLock) })
		}
		return false, nil
	}

	var contenderEntered atomic.Bool
	contenderDone := make(chan error, 1)
	go func() {
		contenderDone <- WithConfinedFileLockTimeout(context.Background(), contenderFD, "state.json", 5*time.Second, contenderIsOnlineOnly, func() error {
			contenderEntered.Store(true)
			return nil
		})
	}()

	select {
	case <-contenderObservedHeldLock:
	case cerr := <-contenderDone:
		t.Fatalf("contender finished before observing held lock: %v", cerr)
	}

	if contenderEntered.Load() {
		t.Fatal("contender entered critical section while holder still held lock")
	}

	release()
	if err := <-holderDone; err != nil {
		t.Fatalf("holder failed: %v", err)
	}
	if err := <-contenderDone; err != nil {
		t.Fatalf("contender failed: %v", err)
	}
	if !contenderEntered.Load() {
		t.Fatal("expected contender to acquire lock after holder released")
	}
}

// TestInterleavingSessionStoreTrackStreamVsSetSuppressed explicitly exercises both
// deterministic orderings (register-before-suppress and suppress-before-register) plus
// concurrent barrier race rounds, proving no registered stream can survive suppression
// without its cancel callback firing.
func TestInterleavingSessionStoreTrackStreamVsSetSuppressed(t *testing.T) {
	storePath := filepath.Join(realTempDir(t), "sessions.json")
	fp := PasswordFingerprint("test-secret-hash")
	store := NewSessionStore(SessionStoreOptions{
		StorePath: func() string { return storePath },
	})

	sess, _, err := store.CreateSession(fp, "Mozilla/5.0", false)
	if err != nil {
		t.Fatalf("CreateSession: %v", err)
	}

	// 1. Explicit deterministic ordering A: TrackStream registers BEFORE SetSuppressed(true).
	t.Run("register-before-suppress", func(t *testing.T) {
		store.SetSuppressed(false)
		var canceled atomic.Bool
		rel, sup, ok := store.TrackStream(sess.ID, fp, func() {
			canceled.Store(true)
		})
		if !ok || sup || rel == nil {
			t.Fatalf("expected registration before suppression to succeed, got ok=%v sup=%v rel=%v", ok, sup, rel != nil)
		}
		defer rel()
		if canceled.Load() {
			t.Fatal("stream canceled prematurely before SetSuppressed(true)")
		}
		store.SetSuppressed(true)
		if !canceled.Load() {
			t.Fatal("SetSuppressed(true) failed to cancel already-registered stream")
		}
	})

	// 2. Explicit deterministic ordering B: SetSuppressed(true) runs BEFORE TrackStream.
	t.Run("suppress-before-register", func(t *testing.T) {
		store.SetSuppressed(true)
		var canceled atomic.Bool
		rel, sup, ok := store.TrackStream(sess.ID, fp, func() {
			canceled.Store(true)
		})
		if ok || !sup || rel != nil {
			if rel != nil {
				rel()
			}
			t.Fatalf("expected TrackStream after SetSuppressed(true) to fail with suppressed=true, got ok=%v sup=%v rel=%v", ok, sup, rel != nil)
		}
		if canceled.Load() {
			t.Fatal("unregistered stream should not have had cancel callback invoked")
		}
	})

	// 3. Concurrent barrier race rounds between TrackStream and SetSuppressed(true).
	t.Run("concurrent-barrier-race", func(t *testing.T) {
		const rounds = 15
		const streamsPerRound = 4

		for round := range rounds {
			store.SetSuppressed(false)
			start := make(chan struct{})
			canceled := make([]atomic.Bool, streamsPerRound)
			registered := make([]atomic.Bool, streamsPerRound)
			sawSuppressed := make([]atomic.Bool, streamsPerRound)
			releases := make([]func(), streamsPerRound)

			var wg sync.WaitGroup
			for i := range streamsPerRound {
				wg.Add(1)
				go func(idx int) {
					defer wg.Done()
					<-start
					rel, sup, ok := store.TrackStream(sess.ID, fp, func() {
						canceled[idx].Store(true)
					})
					registered[idx].Store(ok)
					sawSuppressed[idx].Store(sup)
					releases[idx] = rel
				}(i)
			}
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				store.SetSuppressed(true)
			}()

			close(start)
			wg.Wait()

			for i := range streamsPerRound {
				if releases[i] != nil {
					releases[i]()
				}
				if registered[i].Load() {
					if !canceled[i].Load() {
						t.Fatalf("round %d stream %d registered concurrently with SetSuppressed(true) was NOT canceled", round, i)
					}
				} else if !sawSuppressed[i].Load() {
					t.Fatalf("round %d stream %d failed registration without suppressed=true", round, i)
				}
			}
		}
	})
}

// TestInterleavingSessionPersistLastSeenNeverResurrectsRevokedSession proves that a
// delayed persistLastSeen write racing with an external/concurrent session revocation
// reloads under the shared file lock and never resurrects the revoked session on disk.
func TestInterleavingSessionPersistLastSeenNeverResurrectsRevokedSession(t *testing.T) {
	storePath := filepath.Join(realTempDir(t), "sessions.json")
	fp := PasswordFingerprint("test-secret-hash")

	nowVal := time.Date(2026, 4, 17, 12, 0, 0, 0, time.UTC)
	storeA := NewSessionStore(SessionStoreOptions{
		StorePath: func() string { return storePath },
		Now:       func() time.Time { return nowVal },
	})
	storeB := NewSessionStore(SessionStoreOptions{
		StorePath: func() string { return storePath },
		Now:       func() time.Time { return nowVal },
	})

	sess1, cookie1, err := storeA.CreateSession(fp, "Device-1", false)
	if err != nil {
		t.Fatalf("CreateSession sess1: %v", err)
	}
	sess2, _, err := storeA.CreateSession(fp, "Device-2", false)
	if err != nil {
		t.Fatalf("CreateSession sess2: %v", err)
	}

	// Revoke sess1 via storeB (simulating another daemon instance sharing sessions.json).
	if _, err := storeB.RevokeSession(sess1.ID); err != nil {
		t.Fatalf("RevokeSession sess1: %v", err)
	}

	// Delayed persistLastSeen from storeA (which hadn't reloaded yet) must NOT resurrect sess1.
	storeA.persistLastSeen(storePath, sess1.ID, nowVal.Add(5*time.Minute))

	cookieHdr := RemoteSessionCookie + "=" + cookie1
	if _, ok := storeA.AuthenticateCookieHeader(cookieHdr, fp, false); ok {
		t.Fatal("revoked sess1 was resurrected by persistLastSeen")
	}
	if _, ok := storeB.AuthenticateCookieHeader(cookieHdr, fp, false); ok {
		t.Fatal("revoked sess1 visible in storeB after persistLastSeen")
	}

	// Unrelated sess2 must remain intact on disk.
	stored, exists, err := readStoredSessions(storePath)
	if err != nil || !exists {
		t.Fatalf("readStoredSessions: exists=%v err=%v", exists, err)
	}
	if _, has1 := stored[sess1.ID]; has1 {
		t.Fatal("revoked sess1 reappeared on disk")
	}
	if _, has2 := stored[sess2.ID]; !has2 {
		t.Fatal("unrelated sess2 disappeared from disk")
	}
}

// TestInterleavingSessionStoreRevokeAllCancelsMidFlightTrackStream deterministically forces
// an external instance's CreateSession + local TrackStream to land between RevokeAll's
// initial stream sweep and its file-locked wipe of sessions.json, proving RevokeAll cancels
// mid-flight streams even on post-rename dir-sync failure and invokes callbacks after
// releasing ioMu so re-entrant FlushPendingRevocations cannot deadlock (#2294).
func TestInterleavingSessionStoreRevokeAllCancelsMidFlightTrackStream(t *testing.T) {
	t.Run("normal-wipe-and-reentrant-callback", func(t *testing.T) {
		storePath := filepath.Join(realTempDir(t), "sessions.json")
		fp := PasswordFingerprint("test-secret-hash")

		storeA := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer storeA.Close()
		storeB := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer storeB.Close()

		var (
			lateCanceled      atomic.Bool
			reentrantFinished atomic.Bool
			reentrantErr      error
			lateRelease       func()
			lateSessID        string
			lateErr           error
		)
		storeA.onBeforeRevokeAllLock = func() {
			sessB, _, err := storeB.CreateSession(fp, "External-Device", false)
			if err != nil {
				lateErr = err
				return
			}
			lateSessID = sessB.ID
			rel, sup, ok := storeA.TrackStream(sessB.ID, fp, func() {
				lateCanceled.Store(true)
				// Re-entrantly acquire ioMu via FlushPendingRevocations inside the cancel
				// callback; would self-deadlock if RevokeAll still held ioMu.
				reentrantErr = storeA.FlushPendingRevocations()
				reentrantFinished.Store(true)
			})
			if !ok || sup || rel == nil {
				lateErr = os.ErrInvalid
				return
			}
			lateRelease = rel
		}

		if err := storeA.RevokeAll(); err != nil {
			t.Fatalf("RevokeAll: %v", err)
		}
		storeA.onBeforeRevokeAllLock = nil
		if lateRelease != nil {
			defer lateRelease()
		}
		if lateErr != nil {
			t.Fatalf("mid-flight setup failed: %v", lateErr)
		}
		if !lateCanceled.Load() {
			t.Fatalf("RevokeAll wiped session %s from disk without canceling its mid-flight TrackStream", lateSessID)
		}
		if !reentrantFinished.Load() || reentrantErr != nil {
			t.Fatalf("re-entrant FlushPendingRevocations inside cancel callback failed: finished=%v err=%v", reentrantFinished.Load(), reentrantErr)
		}

		stored, _, err := readStoredSessions(storePath)
		if err != nil {
			t.Fatalf("readStoredSessions: %v", err)
		}
		if len(stored) != 0 {
			t.Fatalf("expected 0 sessions on disk after RevokeAll, got %d", len(stored))
		}
	})

	t.Run("dir-sync-failure-still-cancels-late-stream", func(t *testing.T) {
		storePath := filepath.Join(realTempDir(t), "sessions-syncfail.json")
		fp := PasswordFingerprint("test-secret-hash")

		storeA := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer storeA.Close()
		storeB := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer storeB.Close()

		origSync := syncDirectoryFn
		t.Cleanup(func() { syncDirectoryFn = origSync })

		simSyncErr := errors.New("simulated post-rename dir sync failure")
		var failNextSync atomic.Bool
		syncDirectoryFn = func(dir string) error {
			if failNextSync.Load() {
				return simSyncErr
			}
			return origSync(dir)
		}

		var (
			lateCanceled atomic.Bool
			lateRelease  func()
			lateErr      error
		)
		storeA.onBeforeRevokeAllLock = func() {
			sessB, _, err := storeB.CreateSession(fp, "External-Device", false)
			if err != nil {
				lateErr = err
				return
			}
			rel, sup, ok := storeA.TrackStream(sessB.ID, fp, func() {
				lateCanceled.Store(true)
			})
			if !ok || sup || rel == nil {
				lateErr = os.ErrInvalid
				return
			}
			lateRelease = rel
			// Arm dir-sync failure ONLY for RevokeAll's wipe writeFileAtomically call.
			failNextSync.Store(true)
		}

		err := storeA.RevokeAll()
		storeA.onBeforeRevokeAllLock = nil
		failNextSync.Store(false)
		if lateRelease != nil {
			defer lateRelease()
		}
		if lateErr != nil {
			t.Fatalf("mid-flight setup failed: %v", lateErr)
		}
		if !errors.Is(err, simSyncErr) {
			t.Fatalf("expected RevokeAll to propagate dir-sync error, got %v", err)
		}
		if !lateCanceled.Load() {
			t.Fatal("RevokeAll failed to cancel mid-flight TrackStream when post-rename dir sync failed")
		}
	})

	t.Run("logout-reentrant-callback-no-deadlock", func(t *testing.T) {
		storePath := filepath.Join(realTempDir(t), "sessions-logout.json")
		fp := PasswordFingerprint("logout-secret-hash")
		store := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer store.Close()

		sess, cookie, err := store.CreateSession(fp, "Logout-Device", false)
		if err != nil {
			t.Fatalf("CreateSession: %v", err)
		}
		var (
			canceled          atomic.Bool
			reentrantFinished atomic.Bool
			reentrantErr      error
		)
		rel, _, ok := store.TrackStream(sess.ID, fp, func() {
			canceled.Store(true)
			reentrantErr = store.FlushPendingRevocations()
			reentrantFinished.Store(true)
		})
		if !ok {
			t.Fatal("TrackStream failed")
		}
		defer rel()

		if err := store.RevokeFromCookieHeader(RemoteSessionCookie+"="+cookie, fp, false); err != nil {
			t.Fatalf("RevokeFromCookieHeader: %v", err)
		}
		if !canceled.Load() || !reentrantFinished.Load() || reentrantErr != nil {
			t.Fatalf("logout re-entrant callback failed: canceled=%v finished=%v err=%v", canceled.Load(), reentrantFinished.Load(), reentrantErr)
		}
	})
}

// TestInterleavingSessionStorePasswordRotationCapEvictionAndRateLimit verifies three
// zero-sleep SessionStore concurrency invariants: password-fingerprint rotation cancels
// all streams bound to the old secret, concurrent CreateSession bursts enforce
// maxActiveSessions by evicting the oldest session and canceling its streams, and
// concurrent ReserveLoginAttempt bursts enforce per-IP/global caps with zero map leaks.
func TestInterleavingSessionStorePasswordRotationCapEvictionAndRateLimit(t *testing.T) {
	t.Run("password-rotation-cancels-old-streams", func(t *testing.T) {
		storePath := filepath.Join(realTempDir(t), "sessions-rot.json")
		fpOld := PasswordFingerprint("old-password-hash")
		fpNew := PasswordFingerprint("new-password-hash")
		store := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
		})
		defer store.Close()

		old1, cookie1, err := store.CreateSession(fpOld, "Old-1", false)
		if err != nil {
			t.Fatal(err)
		}
		old2, _, err := store.CreateSession(fpOld, "Old-2", false)
		if err != nil {
			t.Fatal(err)
		}

		var c1, c2 atomic.Bool
		rel1, _, ok1 := store.TrackStream(old1.ID, fpOld, func() { c1.Store(true) })
		rel2, _, ok2 := store.TrackStream(old2.ID, fpOld, func() { c2.Store(true) })
		if !ok1 || !ok2 {
			t.Fatalf("expected initial TrackStream registrations to succeed: ok1=%v ok2=%v", ok1, ok2)
		}
		defer rel1()
		defer rel2()

		// Race concurrent login under new password, auth check with old cookie under new password,
		// and TrackStream of old session under new password.
		start := make(chan struct{})
		var (
			newSess   SessionSummary
			newCookie string
			createErr error
			authOK    atomic.Bool
			trackOK   atomic.Bool
			wg        sync.WaitGroup
		)
		wg.Add(3)
		go func() {
			defer wg.Done()
			<-start
			newSess, newCookie, createErr = store.CreateSession(fpNew, "Rotated-Device", false)
		}()
		go func() {
			defer wg.Done()
			<-start
			if _, ok := store.AuthenticateCookieHeader(RemoteSessionCookie+"="+cookie1, fpNew, false); ok {
				authOK.Store(true)
			}
		}()
		go func() {
			defer wg.Done()
			<-start
			if rel, _, ok := store.TrackStream(old2.ID, fpNew, func() {}); ok {
				trackOK.Store(true)
				rel()
			}
		}()
		close(start)
		wg.Wait()

		if createErr != nil {
			t.Fatalf("CreateSession(fpNew): %v", createErr)
		}
		if authOK.Load() || trackOK.Load() {
			t.Fatalf("old-password session must be rejected after rotation: authOK=%v trackOK=%v", authOK.Load(), trackOK.Load())
		}
		if !c1.Load() || !c2.Load() {
			t.Fatalf("expected both old-password streams canceled on rotation: c1=%v c2=%v", c1.Load(), c2.Load())
		}
		if got, ok := store.AuthenticateCookieHeader(RemoteSessionCookie+"="+newCookie, fpNew, false); !ok || got.ID != newSess.ID {
			t.Fatalf("new-password session must remain valid after rotation: ok=%v got=%+v", ok, got)
		}
	})

	t.Run("max-sessions-cap-eviction", func(t *testing.T) {
		storePath := filepath.Join(realTempDir(t), "sessions-cap.json")
		fp := PasswordFingerprint("cap-secret-hash")
		var clockMu sync.Mutex
		cur := time.Date(2026, 5, 1, 12, 0, 0, 0, time.UTC)
		nextNow := func() time.Time {
			clockMu.Lock()
			defer clockMu.Unlock()
			cur = cur.Add(time.Second)
			return cur
		}
		store := NewSessionStore(SessionStoreOptions{
			StorePath: func() string { return storePath },
			Now:       nextNow,
		})
		defer store.Close()

		var oldestID string
		for i := range maxActiveSessions {
			s, _, err := store.CreateSession(fp, "Seed", false)
			if err != nil {
				t.Fatalf("seed CreateSession %d: %v", i, err)
			}
			if i == 0 {
				oldestID = s.ID
			}
		}
		var oldestCanceled atomic.Bool
		rel, _, ok := store.TrackStream(oldestID, fp, func() { oldestCanceled.Store(true) })
		if !ok {
			t.Fatal("TrackStream(oldest) failed")
		}
		defer rel()

		const burst = 4
		start := make(chan struct{})
		errs := make([]error, burst)
		var wg sync.WaitGroup
		for i := range burst {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				<-start
				_, _, errs[idx] = store.CreateSession(fp, "Burst", false)
			}(i)
		}
		close(start)
		wg.Wait()

		for i, err := range errs {
			if err != nil {
				t.Fatalf("burst CreateSession %d failed: %v", i, err)
			}
		}
		if !oldestCanceled.Load() {
			t.Fatal("expected oldest session's stream to be canceled upon cap eviction")
		}
		stored, _, err := readStoredSessions(storePath)
		if err != nil {
			t.Fatalf("readStoredSessions: %v", err)
		}
		if len(stored) != maxActiveSessions {
			t.Fatalf("expected exactly %d persisted sessions at cap, got %d", maxActiveSessions, len(stored))
		}
		if _, stillThere := stored[oldestID]; stillThere {
			t.Fatal("oldest session survived maxActiveSessions eviction")
		}
	})

	t.Run("concurrent-login-rate-limit-cap", func(t *testing.T) {
		nowVal := time.Date(2026, 5, 1, 12, 0, 0, 0, time.UTC)
		store := NewSessionStore(SessionStoreOptions{
			Now:               func() time.Time { return nowVal },
			MaxAttempts:       3,
			MaxGlobalAttempts: 5,
			Window:            time.Minute,
		})
		defer store.Close()

		releaseInFlight := make(chan struct{})
		var wg sync.WaitGroup

		// Phase 1: Prove per-IP cap (3) independently while global cap (5) still has headroom.
		const burstA = 5
		startA := make(chan struct{})
		checkedA := make(chan struct{}, burstA)
		var admittedA, deniedA atomic.Int32
		for range burstA {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-startA
				fin, retry, ok := store.ReserveLoginAttempt("10.0.0.5")
				if !ok {
					if retry < 1 {
						t.Errorf("expected retryAfter >= 1, got %d", retry)
					}
					deniedA.Add(1)
					checkedA <- struct{}{}
					return
				}
				admittedA.Add(1)
				checkedA <- struct{}{}
				<-releaseInFlight
				fin(LoginFailed)
			}()
		}
		close(startA)
		for range burstA {
			<-checkedA
		}
		if admittedA.Load() != 3 || deniedA.Load() != burstA-3 {
			close(releaseInFlight)
			wg.Wait()
			t.Fatalf("per-IP cap violated independently: admittedA=%d deniedA=%d (want 3/%d)", admittedA.Load(), deniedA.Load(), burstA-3)
		}
		if _, _, ok := store.ReserveLoginAttempt("10.0.0.5"); ok {
			close(releaseInFlight)
			wg.Wait()
			t.Fatal("expected 4th reservation for 10.0.0.5 denied while 3 are held in flight")
		}

		// Phase 2: With 3 global slots held by A, race 4 contenders from client B to fill the
		// remaining 2 global slots (global cap = 5), then verify client C is denied globally.
		const burstB = 4
		startB := make(chan struct{})
		checkedB := make(chan struct{}, burstB)
		var admittedB, deniedB atomic.Int32
		for range burstB {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-startB
				fin, retry, ok := store.ReserveLoginAttempt("10.0.0.6")
				if !ok {
					if retry < 1 {
						t.Errorf("expected retryAfter >= 1, got %d", retry)
					}
					deniedB.Add(1)
					checkedB <- struct{}{}
					return
				}
				admittedB.Add(1)
				checkedB <- struct{}{}
				<-releaseInFlight
				fin(LoginSucceeded)
			}()
		}
		close(startB)
		for range burstB {
			<-checkedB
		}
		if admittedB.Load() != 2 || deniedB.Load() != burstB-2 {
			close(releaseInFlight)
			wg.Wait()
			t.Fatalf("global cap violated with B: admittedB=%d deniedB=%d (want 2/%d)", admittedB.Load(), deniedB.Load(), burstB-2)
		}
		if _, _, ok := store.ReserveLoginAttempt("10.0.0.7"); ok {
			close(releaseInFlight)
			wg.Wait()
			t.Fatal("expected 10.0.0.7 denied while all 5 global slots are held in flight")
		}

		close(releaseInFlight)
		wg.Wait()

		// A recorded 3 failures -> remains locked out; C has remaining global budget (5 - 3 = 2).
		if _, _, ok := store.ReserveLoginAttempt("10.0.0.5"); ok {
			t.Fatal("expected 10.0.0.5 locked out after 3 recorded failures")
		}
		fin, _, ok := store.ReserveLoginAttempt("10.0.0.7")
		if !ok {
			t.Fatal("expected 10.0.0.7 admitted within remaining global budget")
		}
		fin(LoginSucceeded)

		store.mu.Lock()
		inFlightG := len(store.inFlightGlobal)
		inFlightC := len(store.inFlightClient)
		store.mu.Unlock()
		if inFlightG != 0 || inFlightC != 0 {
			t.Fatalf("leaked in-flight rate-limit reservations: global=%d client=%d", inFlightG, inFlightC)
		}
	})
}
