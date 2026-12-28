package server

import (
	"context"
	"sync"
	"testing"
)

// buildTestWorkspaceGeneration supplies a real context for every generation.
func buildTestWorkspaceGeneration(t *testing.T) *workspaceGeneration {
	t.Helper()
	parent, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	return newWorkspaceGeneration(parent, workspaceSnapshot{generation: 1})
}

func TestWorkspaceGenerationRetiresWithoutReaders(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	cancel := g.retire(false)
	if cancel == nil {
		t.Fatal("zero-owner retirement did not schedule cancellation")
	}
	cancel()
	if g.data.ctx.Err() == nil {
		t.Fatal("retired generation still live")
	}
	if again := g.retire(true); again != nil {
		t.Fatal("cancel scheduled twice")
	}
}

func TestWorkspaceGenerationRetainedOwners(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	b, err := a.Retain()
	if err != nil {
		t.Fatal(err)
	}
	if cancel := g.retire(false); cancel != nil {
		t.Fatal("canceled owned generation")
	}
	a.Release()
	if g.data.ctx.Err() != nil {
		t.Fatal("canceled before last release")
	}
	b.Release()
	if g.data.ctx.Err() == nil {
		t.Fatal("last release did not cancel")
	}
	b.Release()
	if _, err := b.Retain(); err == nil {
		t.Fatal("retained a released lease")
	}
	if _, err := a.Snapshot(); err == nil {
		t.Fatal("used a released lease")
	}
}

func TestWorkspaceGenerationForcedRetirement(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	cancel := g.retire(true)
	if cancel == nil {
		t.Fatal("forced retirement must cancel owned generation")
	}
	// Retain must fail even before the scheduled cancellation is invoked.
	if _, err := a.Retain(); err == nil {
		t.Fatal("retained force-retired generation")
	}
	cancel()
	if g.data.ctx.Err() == nil {
		t.Fatal("forced retirement did not cancel")
	}
	a.Release()
}

func TestWorkspaceGenerationFinalReleaseAgainstPublication(t *testing.T) {
	old := buildTestWorkspaceGeneration(t)
	lease, err := old.acquire()
	if err != nil {
		t.Fatal(err)
	}
	if cancel := old.retire(false); cancel != nil {
		t.Fatal("early cancellation")
	}
	pending := make(chan context.CancelFunc)
	proceed := make(chan struct{})
	finished := make(chan struct{})
	go func() {
		// Exact pause after decrement and before the outside-lock cancellation.
		pending <- lease.releaseAction()
		<-proceed
		close(finished)
	}()
	cancel := <-pending
	if cancel == nil {
		t.Fatal("no final cancellation action")
	}
	next := buildTestWorkspaceGeneration(t)
	owner, err := next.acquire()
	if err != nil {
		t.Fatal(err)
	}
	cancel()
	close(proceed)
	<-finished
	if old.data.ctx.Err() == nil || next.data.ctx.Err() != nil {
		t.Fatal("wrong generation canceled")
	}
	if again := lease.releaseAction(); again != nil {
		t.Fatal("duplicate final cancel")
	}
	owner.Release()
}

func TestWorkspaceGenerationRetainReleaseOrders(t *testing.T) {
	for _, retainFirst := range []bool{true, false} {
		t.Run(map[bool]string{true: "retain-first", false: "release-first"}[retainFirst], func(t *testing.T) {
			g := buildTestWorkspaceGeneration(t)
			a, err := g.acquire()
			if err != nil {
				t.Fatal(err)
			}
			if retainFirst {
				b, err := a.Retain()
				if err != nil {
					t.Fatal(err)
				}
				a.Release()
				b.Release()
			} else {
				a.Release()
				if _, err := a.Retain(); err == nil {
					t.Fatal("retained after release")
				}
			}
			cancel := g.retire(false)
			if cancel == nil {
				t.Fatal("leaked owner")
			}
			cancel()
		})
	}
}

func TestWorkspaceGenerationConcurrentRelease(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	g.retire(false)
	start := make(chan struct{})
	var wg sync.WaitGroup
	for range 32 {
		wg.Add(1)
		go func() { defer wg.Done(); <-start; a.Release() }()
	}
	close(start)
	wg.Wait()
	if g.data.ctx.Err() == nil {
		t.Fatal("concurrent releases leaked generation")
	}
	if g.refs != 0 {
		t.Fatalf("refs = %d", g.refs)
	}
}

func TestWorkspaceGenerationShutdown(t *testing.T) {
	ctx, stop := context.WithCancel(context.Background())
	g := newWorkspaceGeneration(ctx, workspaceSnapshot{})
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	stop()
	if _, err := g.acquire(); err == nil {
		t.Fatal("acquired canceled generation")
	}
	if _, err := a.Retain(); err == nil {
		t.Fatal("retained canceled generation")
	}
	a.Release()
}

func TestWorkspaceGenerationReleaseDoesNotNeedWorkspaceWriter(t *testing.T) {
	// Simulate a submit holding workspaceMu.RLock. Routine leaf operations
	// must finish without attempting workspaceMu.Lock.
	var workspaceMu sync.RWMutex
	g := buildTestWorkspaceGeneration(t)
	workspaceMu.RLock()
	defer workspaceMu.RUnlock()
	workspaceMu.RLock()
	a, err := g.acquire()
	workspaceMu.RUnlock()
	if err != nil {
		t.Fatal(err)
	}
	b, err := a.Retain()
	if err != nil {
		t.Fatal(err)
	}
	a.Release()
	b.Release()
}

func TestWorkspaceGenerationGracefulRetainAfterRetirement(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	if cancel := g.retire(false); cancel != nil {
		t.Fatal("early cancellation")
	}
	if _, err := g.acquire(); err == nil {
		t.Fatal("new owner acquired retired generation")
	}
	b, err := a.Retain()
	if err != nil {
		t.Fatal(err)
	}
	a.Release()
	view, err := b.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if view.cancel != nil {
		t.Fatal("borrowed view exposes cancellation")
	}
	if view.ctx.Err() != nil {
		t.Fatal("retained view canceled too soon")
	}
	b.Release()
	if view.ctx.Err() == nil {
		t.Fatal("last retained owner leaked context")
	}
}

func TestWorkspaceGenerationCurrentZeroOwnersStaysLive(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	a.Release()
	if g.data.ctx.Err() != nil {
		t.Fatal("current generation canceled at zero owners")
	}
	b, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	b.Release()
}
