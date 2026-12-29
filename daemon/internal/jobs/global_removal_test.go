package jobs

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func newGlobalRemovalTestManager(t *testing.T) *Manager {
	t.Helper()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: t.TempDir(),
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = mgr.Close(context.Background()) })
	return mgr
}

func finishedGlobalRemovalTestJob(t *testing.T, mgr *Manager) string {
	t.Helper()
	snap, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait: %v", err)
	}
	return snap.ID()
}

func awaitGlobalRemoval(t *testing.T, sub *GlobalSubscription, jobID string) {
	t.Helper()
	deadline := time.After(5 * time.Second)
	for {
		select {
		case ev, ok := <-sub.Events():
			if !ok {
				t.Fatalf("global stream closed before job %s was reported removed", jobID)
			}
			if ev.JobID == jobID && ev.Type == GlobalEventRemoved {
				return
			}
		case <-deadline:
			t.Fatalf("global stream never reported job %s removed", jobID)
		}
	}
}

// Desktop windows stop polling while the global stream is healthy, so job removals made by
// another client must reach them on that stream.
func TestRemoveHistoryPublishesRemovalToGlobalSubscribers(t *testing.T) {
	t.Parallel()
	mgr := newGlobalRemovalTestManager(t)
	jobID := finishedGlobalRemovalTestJob(t, mgr)
	sub := mgr.SubscribeGlobal(false)
	defer sub.Unsubscribe()

	if _, err := mgr.RemoveHistory([]string{jobID}, false, true); err != nil {
		t.Fatalf("RemoveHistory: %v", err)
	}
	awaitGlobalRemoval(t, sub, jobID)
}

func TestHistoryPruneReleasePublishesRemovalToGlobalSubscribers(t *testing.T) {
	t.Parallel()
	mgr := newGlobalRemovalTestManager(t)
	jobID := finishedGlobalRemovalTestJob(t, mgr)
	sub := mgr.SubscribeGlobal(false)
	defer sub.Unsubscribe()

	mgr.history.mu.Lock()
	mgr.history.policy = HistoryPolicy{Explicit: true}
	mgr.history.mu.Unlock()
	mgr.history.Prune(mgr.canReleaseHistory, mgr.historyRemoved)
	awaitGlobalRemoval(t, sub, jobID)
}

func TestHistoryPruneFailedRetirementDoesNotPublishRemoval(t *testing.T) {
	mgr := newGlobalRemovalTestManager(t)
	id := finishedGlobalRemovalTestJob(t, mgr)
	sub := mgr.SubscribeGlobal(false)
	defer sub.Unsubscribe()
	// A nonempty directory at the retirement destination makes rename fail on every platform.
	blocked := filepath.Join(mgr.JobsDir(), id+".json.retired")
	if err := os.Mkdir(blocked, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(blocked, "child"), []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	mgr.history.mu.Lock()
	mgr.history.policy = HistoryPolicy{Explicit: true}
	mgr.history.mu.Unlock()
	mgr.history.Prune(mgr.canReleaseHistory, mgr.historyRemoved)
	select {
	case ev := <-sub.Events():
		t.Fatalf("failed retirement published %+v", ev)
	default:
	}
	mgr.mu.Lock()
	_, present := mgr.jobs[id]
	mgr.mu.Unlock()
	if !present {
		t.Fatal("failed retirement removed live memory record")
	}
}

func TestHistoryPruneFailedLogUnlinkKeepsAccounting(t *testing.T) {
	mgr := newGlobalRemovalTestManager(t)
	id := finishedGlobalRemovalTestJob(t, mgr)
	logPath := filepath.Join(mgr.JobsDir(), id+".log")
	if err := os.Remove(logPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(logPath, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(logPath, "child"), []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	mgr.history.mu.Lock()
	mgr.history.policy = HistoryPolicy{Explicit: true}
	entry := mgr.history.entries[id]
	entry.keepRecord = true
	before := entry.logBytes
	mgr.history.mu.Unlock()
	if before == 0 {
		t.Fatal("fixture has no accounted log bytes")
	}
	mgr.history.Prune(mgr.canReleaseHistory)
	mgr.history.mu.Lock()
	after := entry.logBytes
	mgr.history.mu.Unlock()
	if after != before {
		t.Fatalf("failed unlink reclaimed bytes: before=%d after=%d", before, after)
	}
}
