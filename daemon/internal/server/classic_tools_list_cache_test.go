package server

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func classicToolsListTestKey(command byte) func(epoch uint64) classicToolsListKey {
	return func(epoch uint64) classicToolsListKey {
		return classicToolsListKey{Tools: toolsCacheKey{Epoch: epoch}, Command: [32]byte{command}}
	}
}

// TestClassicToolsListCacheSharesOneRunBetweenConcurrentConsumers covers #2914: two consumers
// asking at once share one `tools list` run, and later ones reuse its output.
func TestClassicToolsListCacheSharesOneRunBetweenConcurrentConsumers(t *testing.T) {
	t.Parallel()
	c := newClassicToolsListCache()
	c.walkStorage = func([]byte) (string, error) { return "1 GB", nil }
	var runs atomic.Int32
	release := make(chan struct{})
	run := func() (string, string, bool, error) {
		runs.Add(1)
		<-release
		return "scripts/run-wgsextract.sh", `{"details":{"tools":[]}}`, true, nil
	}
	entries := make([]*classicToolsListEntry, 2)
	var wg sync.WaitGroup
	for i := range entries {
		wg.Add(1)
		go func() {
			defer wg.Done()
			entry, err := c.get(context.Background(), classicToolsListTestKey(1), false, run)
			if err != nil {
				t.Errorf("get: %v", err)
			}
			entries[i] = entry
		}()
	}
	// Both consumers are waiting before the run finishes.
	deadline := time.Now().Add(5 * time.Second)
	for {
		c.mu.Lock()
		waiting := c.flights[classicToolsListTestKey(1)(0)] != nil
		c.mu.Unlock()
		if waiting || time.Now().After(deadline) {
			break
		}
		time.Sleep(time.Millisecond)
	}
	close(release)
	wg.Wait()
	if runs.Load() != 1 || entries[0] == nil || entries[0] != entries[1] {
		t.Fatalf("runs=%d entries=%p,%p, want one run shared by both", runs.Load(), entries[0], entries[1])
	}
	again, err := c.get(context.Background(), classicToolsListTestKey(1), false, run)
	if err != nil || again != entries[0] || runs.Load() != 1 {
		t.Fatalf("repeat get ran again or returned another entry: runs=%d err=%v", runs.Load(), err)
	}
	if got := c.toolsStorage(context.Background(), again)(nil); got != "1 GB" {
		t.Fatalf("storage = %q, want the background walk's 1 GB", got)
	}
}

// TestClassicToolsListCacheDropsRunsAcrossInvalidation covers #2914: a run that finishes
// after a tool change was invalidated isn't kept, a different key (config or command
// change) runs again, and failed or unreadable runs aren't kept.
func TestClassicToolsListCacheDropsRunsAcrossInvalidation(t *testing.T) {
	t.Parallel()
	c := newClassicToolsListCache()
	c.walkStorage = func([]byte) (string, error) { return "", nil }
	var runs atomic.Int32
	started := make(chan struct{})
	release := make(chan struct{})
	slow := func() (string, string, bool, error) {
		runs.Add(1)
		close(started)
		<-release
		return "p", "{}", true, nil
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		if _, err := c.get(context.Background(), classicToolsListTestKey(1), false, slow); err != nil {
			t.Errorf("get: %v", err)
		}
	}()
	<-started
	c.invalidate()
	close(release)
	<-done
	fast := func() (string, string, bool, error) { runs.Add(1); return "p", "{}", true, nil }
	if _, err := c.get(context.Background(), classicToolsListTestKey(1), false, fast); err != nil || runs.Load() != 2 {
		t.Fatalf("output of a run invalidated midway was kept: runs=%d err=%v", runs.Load(), err)
	}
	if _, err := c.get(context.Background(), classicToolsListTestKey(2), false, fast); err != nil || runs.Load() != 3 {
		t.Fatalf("a changed key reused another output: runs=%d err=%v", runs.Load(), err)
	}

	failing := func() (string, string, bool, error) { runs.Add(1); return "", "", false, errors.New("boom") }
	if _, err := c.get(context.Background(), classicToolsListTestKey(3), false, failing); err == nil {
		t.Fatal("want the run's error")
	}
	unreadable := func() (string, string, bool, error) { runs.Add(1); return "p", "not json", false, nil }
	if entry, err := c.get(context.Background(), classicToolsListTestKey(3), false, unreadable); err != nil || entry.stdout != "not json" {
		t.Fatalf("unreadable output not handed to the transform: %v", err)
	}
	if _, err := c.get(context.Background(), classicToolsListTestKey(3), false, fast); err != nil || runs.Load() != 6 {
		t.Fatalf("a failed or unreadable run was kept: runs=%d err=%v", runs.Load(), err)
	}
}

// TestClassicToolsListStorageWalkFailureIsNotKept covers #2914: a storage walk that fails or
// panics doesn't leave its result behind, so the next caller walks again.
func TestClassicToolsListStorageWalkFailureIsNotKept(t *testing.T) {
	t.Parallel()
	c := newClassicToolsListCache()
	var walks atomic.Int32
	c.walkStorage = func([]byte) (string, error) {
		switch walks.Add(1) {
		case 1:
			return "", errors.New("walk failed")
		case 2:
			panic("walk panicked")
		default:
			return "2 GB", nil
		}
	}
	entry := &classicToolsListEntry{stdout: `{"details":{"tools":[]}}`}
	storage := c.toolsStorage(context.Background(), entry)
	// The failed walks fall back to walking this tool list directly (nothing to count here).
	if got := storage(nil); got != "" {
		t.Fatalf("after a failed walk storage = %q, want the direct walk's empty result", got)
	}
	if got := storage(nil); got != "" {
		t.Fatalf("after a panicked walk storage = %q, want the direct walk's empty result", got)
	}
	if got := storage(nil); got != "2 GB" || walks.Load() != 3 {
		t.Fatalf("storage = %q after %d walks, want a fresh walk's 2 GB", got, walks.Load())
	}
	if got := storage(nil); got != "2 GB" || walks.Load() != 3 {
		t.Fatalf("a finished walk ran again: %d walks", walks.Load())
	}

	// A caller that stops waiting doesn't cancel or spoil the shared walk.
	block := make(chan struct{})
	c.walkStorage = func([]byte) (string, error) { <-block; return "3 GB", nil }
	other := &classicToolsListEntry{stdout: "{}"}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got := c.toolsStorage(ctx, other)(nil); got != "" {
		t.Fatalf("cancelled caller got %q", got)
	}
	close(block)
	if got := c.toolsStorage(context.Background(), other)(nil); got != "3 GB" {
		t.Fatalf("storage after a cancelled caller = %q, want 3 GB", got)
	}
}
