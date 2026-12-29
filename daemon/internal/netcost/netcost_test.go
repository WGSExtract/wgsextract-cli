package netcost

import (
	"testing"
	"time"
)

func TestCompletionCannotRemainJoinable(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	finished := make(chan string, 1)
	go func() {
		finished <- detect(func() string {
			close(started)
			<-release
			return Constrained
		})
	}()
	<-started
	inflightMu.Lock()
	call := inflight
	close(release)
	completed := false
	select {
	case <-call.done:
		completed = true
	case <-time.After(time.Second):
	}
	inflightMu.Unlock()
	if got := <-finished; got != Constrained {
		t.Fatalf("got %s", got)
	}
	if completed {
		t.Fatal("completion was published while the call remained joinable")
	}
	if got := detect(func() string { return Unconstrained }); got != Unconstrained {
		t.Fatalf("completed probe was reused: %s", got)
	}
}
