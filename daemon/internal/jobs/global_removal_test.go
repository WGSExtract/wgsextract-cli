package jobs

import (
	"context"
	"fmt"
	"io"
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

	if !mgr.canReleaseHistory(jobID, true) {
		t.Fatalf("finished job %s should be releasable", jobID)
	}
	awaitGlobalRemoval(t, sub, jobID)
}
