package server

import (
	"context"
	"errors"
	"sync"
)

var errWorkspaceLeaseClosed = errors.New("workspace generation is no longer available")

// workspaceGeneration owns immutable snapshot data and its context lifetime.
// Lock order: workspaceMu (RLock on acquire, Lock on publish)
// then mu. Retain/Release take only mu. Never take another lock or run a
// cancellation callback while holding mu.
type workspaceGeneration struct {
	workspaceSnapshot
	mu                    sync.Mutex
	refs                  int
	retired               bool
	keepUntilShutdown     bool
	cancellationScheduled bool
	cancel                context.CancelFunc
}

func newWorkspaceGeneration(parent context.Context, data workspaceSnapshot) *workspaceGeneration {
	ctx, cancel := context.WithCancel(parent)
	data.upstream = cloneURL(data.upstream)
	data.ctx = ctx
	return &workspaceGeneration{workspaceSnapshot: data, cancel: cancel}
}

// workspaceLease must not be copied; each owner receives a distinct pointer.
// released is guarded by generation.mu, including concurrent Retain/Release.
type workspaceLease struct {
	generation *workspaceGeneration
	released   bool
}

// acquire is called while the publisher's workspace read lock is held. It
// rejects retired generations; only existing owners may retain those.
func (g *workspaceGeneration) acquire() (*workspaceLease, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.retired || g.cancellationScheduled || g.ctx.Err() != nil {
		return nil, errWorkspaceLeaseClosed
	}
	g.refs++
	return &workspaceLease{generation: g}, nil
}

// Snapshot is a borrowed view valid only while this lease is held. Services
// keep their existing independent ownership; releasing a lease never closes them.
func (l *workspaceLease) Snapshot() (workspaceSnapshot, error) {
	g := l.generation
	g.mu.Lock()
	defer g.mu.Unlock()
	if l.released {
		return workspaceSnapshot{}, errWorkspaceLeaseClosed
	}
	data := g.workspaceSnapshot
	data.upstream = cloneURL(data.upstream)
	return data, nil
}

// mustSnapshot is for an owner borrowing its own live lease. A released
// lease here is a programming error, not a cancellation or shutdown.
func (l *workspaceLease) mustSnapshot() workspaceSnapshot {
	ws, err := l.Snapshot()
	if err != nil {
		panic(err)
	}
	return ws
}

func (l *workspaceLease) Retain() (*workspaceLease, error) {
	g := l.generation
	g.mu.Lock()
	defer g.mu.Unlock()
	if l.released || g.cancellationScheduled || g.ctx.Err() != nil {
		return nil, errWorkspaceLeaseClosed
	}
	g.refs++
	return &workspaceLease{generation: g}, nil
}

func (l *workspaceLease) Release() {
	if cancel := l.releaseAction(); cancel != nil {
		cancel()
	}
}

// releaseAction separates the leaf-locked transition from cancellation. Tests
// can pause precisely between final decrement and invoking the cancel action.
func (l *workspaceLease) releaseAction() context.CancelFunc {
	g := l.generation
	g.mu.Lock()
	defer g.mu.Unlock()
	if l.released {
		return nil
	}
	l.released = true
	g.refs--
	return g.scheduleCancelLocked(false)
}

// Unleased snapshots may still be using this generation after its last
// lease is released. Until all consumers own leases, only server shutdown
// may cancel a gracefully replaced generation.
func (g *workspaceGeneration) retireUntilShutdown() {
	g.mu.Lock()
	g.retired = true
	g.keepUntilShutdown = true
	g.mu.Unlock()
}

// retire marks a replaced generation while the publisher holds workspaceMu.
// Invoke the returned action only after releasing BOTH locks. A forced retire
// schedules cancellation even with live owners; each action is returned once.
func (g *workspaceGeneration) retire(force bool) context.CancelFunc {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.retired = true
	return g.scheduleCancelLocked(force)
}

func (g *workspaceGeneration) scheduleCancelLocked(force bool) context.CancelFunc {
	if g.keepUntilShutdown || g.cancellationScheduled || !g.retired || (!force && g.refs != 0) {
		return nil
	}
	g.cancellationScheduled = true
	return g.cancel
}
