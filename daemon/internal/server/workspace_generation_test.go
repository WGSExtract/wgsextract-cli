package server

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
)

// buildTestWorkspaceGeneration supplies a real context for every generation.
func buildTestWorkspaceGeneration(t *testing.T) *workspaceGeneration {
	t.Helper()
	parent, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	return newWorkspaceGeneration(parent, workspaceSnapshot{generation: 1})
}

func acquireTestWorkspace(t *testing.T, s *Server) *workspaceLease {
	t.Helper()
	owner, err := s.acquireWorkspace()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Release)
	return owner
}

func testWorkspaceLease(t *testing.T, g *workspaceGeneration) *workspaceLease {
	t.Helper()
	owner, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Release)
	return owner
}

func buildTestWorkspaceLease(t *testing.T) *workspaceLease {
	t.Helper()
	return testWorkspaceLease(t, buildTestWorkspaceGeneration(t))
}

func testWorkspaceView(t *testing.T, data workspaceSnapshot) workspaceSnapshot {
	t.Helper()
	return testWorkspaceLease(t, newWorkspaceGeneration(t.Context(), data)).mustSnapshot()
}

func TestWorkspaceGenerationRetiresWithoutReaders(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	cancel := g.retire(false)
	if cancel == nil {
		t.Fatal("zero-owner retirement did not schedule cancellation")
	}
	cancel()
	if g.ctx.Err() == nil {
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
	if g.ctx.Err() != nil {
		t.Fatal("canceled before last release")
	}
	b.Release()
	if g.ctx.Err() == nil {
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
	if g.ctx.Err() == nil {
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
	if old.ctx.Err() == nil || next.ctx.Err() != nil {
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
	if g.ctx.Err() == nil {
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

func TestWorkspaceGenerationConcurrentLifecycle(t *testing.T) {
	g := buildTestWorkspaceGeneration(t)
	a, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	b, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	var cancels atomic.Int32
	applyCancel := func(cancel context.CancelFunc) {
		if cancel != nil {
			cancels.Add(1)
			cancel()
		}
	}
	// Observe Release's returned action so every cancellation is counted.
	release := func(lease *workspaceLease) { applyCancel(lease.releaseAction()) }
	var retained, acquired *workspaceLease
	operations := []func(){
		func() {
			var err error
			retained, err = a.Retain()
			if err != nil && !errors.Is(err, errWorkspaceLeaseClosed) {
				t.Errorf("Retain: %v", err)
			}
			if err == nil && (retained == nil || retained.generation != g) {
				t.Error("Retain did not return an owner of the same generation")
			}
		},
		func() { release(a) },
		func() {
			var err error
			acquired, err = g.acquire()
			if err != nil && !errors.Is(err, errWorkspaceLeaseClosed) {
				t.Errorf("acquire: %v", err)
			}
			if err == nil && (acquired == nil || acquired.generation != g) {
				t.Error("acquire did not return an owner of the generation")
			}
		},
		func() {
			view, err := b.Snapshot()
			if err != nil && !errors.Is(err, errWorkspaceLeaseClosed) {
				t.Errorf("Snapshot: %v", err)
			}
			if err == nil && view.ctx != g.ctx {
				t.Error("Snapshot returned the wrong context")
			}
		},
		// Snapshot must also race its own owner's release: retirement alone
		// does not mutate the fields read by Snapshot.
		func() { release(b) },
		func() { applyCancel(g.retire(false)) },
	}
	start := make(chan struct{})
	var ready, done sync.WaitGroup
	ready.Add(len(operations))
	done.Add(len(operations))
	for _, operation := range operations {
		go func() {
			defer done.Done()
			ready.Done()
			<-start
			operation()
		}()
	}
	ready.Wait()
	close(start)
	done.Wait()
	for _, lease := range []*workspaceLease{retained, acquired} {
		if lease != nil {
			release(lease)
		}
	}
	if g.refs != 0 {
		t.Fatalf("refs = %d after every owner released", g.refs)
	}
	if g.ctx.Err() == nil {
		t.Error("retired generation still live after all owners released")
	}
	if got := cancels.Load(); got != 1 {
		t.Errorf("cancel actions returned = %d, want 1", got)
	}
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
	if g.ctx.Err() != nil {
		t.Fatal("current generation canceled at zero owners")
	}
	b, err := g.acquire()
	if err != nil {
		t.Fatal(err)
	}
	b.Release()
}

func TestWorkspaceGenerationPublicationWithLease(t *testing.T) {
	s, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	initial := s.workspace
	if initial.generation != 1 || initial.upstream != nil || initial.admissionGate == nil {
		t.Fatal("unexpected initial workspace")
	}
	if _, ok, err := s.swapWorkspaceIfGeneration(0, nil, "", true); err != nil || ok || s.workspace != initial {
		t.Fatal("stale conditional swap changed the workspace")
	}
	lease, err := initial.acquire()
	if err != nil {
		t.Fatal(err)
	}
	defer lease.Release()
	if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
		t.Fatal(err)
	}
	if _, err := initial.acquire(); !errors.Is(err, errWorkspaceLeaseClosed) {
		t.Fatal("gracefully replaced generation still accepts new leases")
	}
	retained, err := lease.Retain()
	if err != nil {
		t.Fatal(err)
	}
	defer retained.Release()
	lease.Release()
	if initial.ctx.Err() != nil {
		t.Fatal("graceful replacement canceled a retained generation")
	}

	beforeMove := s.workspace
	moving, err := beforeMove.acquire()
	if err != nil {
		t.Fatal(err)
	}
	defer moving.Release()
	s.detachWorkspaceForMove()
	if beforeMove.ctx.Err() != context.Canceled || s.workspace.ctx.Err() != nil {
		t.Fatal("forced move did not cancel only its predecessor")
	}
	if _, err := moving.Retain(); !errors.Is(err, errWorkspaceLeaseClosed) {
		t.Fatal("retained a force-retired generation")
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	if initial.ctx.Err() != context.Canceled || s.workspace.ctx.Err() != context.Canceled {
		t.Fatal("shutdown did not cancel both retained and current contexts")
	}
}
