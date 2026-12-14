package auth

import (
	"context"
	"encoding/json"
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

	sess, _, err := store.CreateSession(fp, "Mozilla/5.0")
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

	sess1, cookie1, err := storeA.CreateSession(fp, "Device-1")
	if err != nil {
		t.Fatalf("CreateSession sess1: %v", err)
	}
	sess2, _, err := storeA.CreateSession(fp, "Device-2")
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
	if _, ok := storeA.AuthenticateCookieHeader(cookieHdr, fp); ok {
		t.Fatal("revoked sess1 was resurrected by persistLastSeen")
	}
	if _, ok := storeB.AuthenticateCookieHeader(cookieHdr, fp); ok {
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
