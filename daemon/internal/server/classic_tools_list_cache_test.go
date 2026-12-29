package server

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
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
	synctest.Test(t, func(t *testing.T) {
		c := newClassicToolsListCache(t.Context())
		owner := buildTestWorkspaceLease(t)
		c.walkStorage = func(context.Context, []byte) (string, error) { return "1 GB", nil }
		var runs atomic.Int32
		release := make(chan struct{})
		run := func(context.Context) (string, string, bool, error) {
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
				entry, err := c.get(context.Background(), owner, classicToolsListTestKey(1), false, true, run)
				if err != nil {
					t.Errorf("get: %v", err)
				}
				entries[i] = entry
			}()
		}
		// Both consumers are blocked on the same flight, not a later cache hit.
		synctest.Wait()
		if runs.Load() != 1 || entries[0] != nil || entries[1] != nil {
			t.Errorf("before release: runs=%d entries=%v", runs.Load(), entries)
		}
		close(release)
		wg.Wait()
		if runs.Load() != 1 || entries[0] == nil || entries[0] != entries[1] {
			t.Fatalf("runs=%d entries=%p,%p, want one run shared by both", runs.Load(), entries[0], entries[1])
		}
		again, err := c.get(context.Background(), owner, classicToolsListTestKey(1), false, true, run)
		if err != nil || again != entries[0] || runs.Load() != 1 {
			t.Fatalf("repeat get ran again or returned another entry: runs=%d err=%v", runs.Load(), err)
		}
		if got := again.toolsStorage(t.Context())(nil); got != "1 GB" {
			t.Fatalf("storage = %q, want the background walk's 1 GB", got)
		}
	})
}

// TestClassicToolsListCacheDropsRunsAcrossInvalidation covers #2914: a run that finishes
// after a tool change was invalidated isn't kept, a different key (config or command
// change) runs again, and failed or unreadable runs aren't kept.
func TestClassicToolsListCacheDropsRunsAcrossInvalidation(t *testing.T) {
	t.Parallel()
	c := newClassicToolsListCache(t.Context())
	owner := buildTestWorkspaceLease(t)
	c.walkStorage = func(context.Context, []byte) (string, error) { return "", nil }
	var runs atomic.Int32
	started := make(chan struct{})
	release := make(chan struct{})
	slow := func(ctx context.Context) (string, string, bool, error) {
		runs.Add(1)
		close(started)
		<-release
		if ctx.Err() == nil {
			t.Error("invalidation did not cancel the CLI run")
		}
		return "p", "{}", true, nil
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		if _, err := c.get(context.Background(), owner, classicToolsListTestKey(1), false, true, slow); err == nil {
			t.Error("invalidated run returned stale output")
		}
	}()
	<-started
	c.invalidate()
	close(release)
	<-done
	fast := func(context.Context) (string, string, bool, error) { runs.Add(1); return "p", "{}", true, nil }
	if _, err := c.get(context.Background(), owner, classicToolsListTestKey(1), false, true, fast); err != nil || runs.Load() != 2 {
		t.Fatalf("output of a run invalidated midway was kept: runs=%d err=%v", runs.Load(), err)
	}
	if _, err := c.get(context.Background(), owner, classicToolsListTestKey(2), false, true, fast); err != nil || runs.Load() != 3 {
		t.Fatalf("a changed key reused another output: runs=%d err=%v", runs.Load(), err)
	}

	failing := func(context.Context) (string, string, bool, error) {
		runs.Add(1)
		return "", "", false, errors.New("boom")
	}
	if _, err := c.get(context.Background(), owner, classicToolsListTestKey(3), false, true, failing); err == nil {
		t.Fatal("want the run's error")
	}
	unreadable := func(context.Context) (string, string, bool, error) { runs.Add(1); return "p", "not json", false, nil }
	if entry, err := c.get(context.Background(), owner, classicToolsListTestKey(3), false, true, unreadable); err != nil || entry.stdout != "not json" {
		t.Fatalf("unreadable output not handed to the transform: %v", err)
	}
	if _, err := c.get(context.Background(), owner, classicToolsListTestKey(3), false, true, fast); err != nil || runs.Load() != 6 {
		t.Fatalf("a failed or unreadable run was kept: runs=%d err=%v", runs.Load(), err)
	}
}

// TestClassicToolsListStorageWalkFailureIsNotKept covers #2914: a storage walk that fails or
// panics doesn't leave its result behind, so the next caller walks again.
func TestClassicToolsListStorageWalkFailureIsNotKept(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c := newClassicToolsListCache(t.Context())
		owner := buildTestWorkspaceLease(t)
		var walks atomic.Int32
		c.walkStorage = func(context.Context, []byte) (string, error) {
			assertWorkspaceRefs(t, owner.generation, 2)
			switch walks.Add(1) {
			case 1:
				return "", errors.New("walk failed")
			case 2:
				panic("walk panicked")
			default:
				return "2 GB", nil
			}
		}
		run := func(context.Context) (string, string, bool, error) { return "p", "{}", true, nil }
		for i, want := range []string{"", "", "2 GB", "2 GB"} {
			entry, err := c.get(t.Context(), owner, classicToolsListTestKey(1), false, true, run)
			if err != nil {
				t.Fatal(err)
			}
			if got := entry.toolsStorage(t.Context())(nil); got != want || walks.Load() != min(int32(i+1), 3) {
				t.Fatalf("request %d: storage = %q after %d walks, want %q", i, got, walks.Load(), want)
			}
			synctest.Wait()
			assertWorkspaceRefs(t, owner.generation, 1)
		}
	})
}

func TestClassicToolsListToolStatusHitDoesNotRetryFailedStorageWalk(t *testing.T) {
	t.Parallel()
	synctest.Test(t, func(t *testing.T) {
		c := newClassicToolsListCache(t.Context())
		owner := buildTestWorkspaceLease(t)
		var runs, walks atomic.Int32
		c.walkStorage = func(context.Context, []byte) (string, error) {
			walks.Add(1)
			return "partial", errors.New("walk failed")
		}
		run := func(context.Context) (string, string, bool, error) {
			runs.Add(1)
			return "scripts/run-wgsextract.sh", `{"details":{"tools":[]}}`, true, nil
		}
		load := func(export string) *classicToolsListEntry {
			t.Helper()
			entry, err := c.get(t.Context(), owner, classicToolsListTestKey(1), false, export == "items", run)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := classic.ApplyTransformWithToolsStorage(entry.sourcePath, "transforms/tools.mjs", export, []byte(entry.stdout), entry.toolsStorage(t.Context())); err != nil {
				t.Fatal(err)
			}
			return entry
		}
		first := load("items")
		<-first.storage.done
		if first.storage.ok || walks.Load() != 1 {
			t.Fatalf("initial walk: complete=%v walks=%d, want one failed walk", first.storage.ok, walks.Load())
		}
		for range 2 {
			load("toolStatus")
			synctest.Wait()
			if runs.Load() != 1 || walks.Load() != 1 {
				t.Fatalf("matrix hit: runs=%d walks=%d, want one run and no retry", runs.Load(), walks.Load())
			}
		}
		retry := load("items")
		<-retry.storage.done
		if runs.Load() != 1 || walks.Load() != 2 {
			t.Fatalf("table hit: runs=%d walks=%d, want one run and one retry", runs.Load(), walks.Load())
		}
	})
}

func TestClassicToolsListStorageRecoversAfterIncompleteWalk(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")
	root := t.TempDir()
	good := filepath.Join(root, "good.jar")
	other := filepath.Join(root, "other.jar")
	if err := os.WriteFile(good, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	tools := []map[string]any{
		{"environment": "jartools", "path": `java -jar "` + good + `"`},
		{"environment": "jartools", "path": `java -jar "` + other + `"`},
	}
	raw, err := json.Marshal(map[string]any{"details": map[string]any{"tools": tools}})
	if err != nil {
		t.Fatal(err)
	}
	c := newClassicToolsListCache(t.Context())
	owner := buildTestWorkspaceLease(t)
	var runs atomic.Int32
	run := func(context.Context) (string, string, bool, error) {
		runs.Add(1)
		return "p", string(raw), true, nil
	}
	check := func(want string, complete bool) {
		t.Helper()
		entry, err := c.get(t.Context(), owner, classicToolsListTestKey(1), false, true, run)
		if err != nil {
			t.Fatal(err)
		}
		got := entry.toolsStorage(t.Context())(tools)
		if base := classic.ToolsStorage(tools); got != base || got != want || entry.storage.ok != complete || runs.Load() != 1 {
			t.Fatalf("storage = %q (base %q, want %q) complete=%v, runs=%d", got, base, want, entry.storage.ok, runs.Load())
		}
	}
	check("3 B", false) // The second jar is inaccessible.
	if err := os.Mkdir(other, 0o755); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(other, "file")
	if runtime.GOOS != "windows" {
		// A backslash is legal on Unix but rejected by confined.StatChildNoFollow.
		bad := filepath.Join(other, `bad\name`)
		if err := os.WriteFile(bad, []byte("1234"), 0o600); err != nil {
			t.Fatal(err)
		}
		check("3 B", false)
		if err := os.Rename(bad, file); err != nil {
			t.Fatal(err)
		}
	} else if err := os.WriteFile(file, []byte("1234"), 0o600); err != nil {
		t.Fatal(err)
	}
	check("7 B", true)
}

func TestClassicToolsListCancelledWaiterDoesNotCancelSharedWork(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := newClassicToolsListCache(t.Context())
		owner := buildTestWorkspaceLease(t)
		var runs, walks atomic.Int32
		releaseRun, releaseWalk := make(chan struct{}), make(chan struct{})
		run := func(ctx context.Context) (string, string, bool, error) {
			runs.Add(1)
			<-releaseRun
			return "p", "{}", true, ctx.Err()
		}
		c.walkStorage = func(ctx context.Context, _ []byte) (string, error) {
			walks.Add(1)
			<-releaseWalk
			return "3 GB", ctx.Err()
		}
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		key := classicToolsListTestKey(1)
		go func() {
			if _, err := c.get(ctx, owner, key, true, true, run); err == nil {
				t.Error("cancelled caller did not stop waiting")
			}
		}()
		synctest.Wait()
		cancel()
		synctest.Wait()
		go func() {
			entry, err := c.get(t.Context(), owner, key, true, true, run)
			if err != nil {
				t.Error(err)
				return
			}
			if got := entry.toolsStorage(ctx)(nil); got != "" {
				t.Errorf("cancelled walk waiter got %q", got)
			}
		}()
		synctest.Wait()
		assertWorkspaceRefs(t, owner.generation, 2)
		close(releaseRun)
		synctest.Wait()
		assertWorkspaceRefs(t, owner.generation, 2)
		close(releaseWalk)
		synctest.Wait()
		entry, err := c.get(t.Context(), owner, key, false, true, run)
		assertWorkspaceRefs(t, owner.generation, 1)
		if err != nil {
			t.Fatal(err)
		}
		if got := entry.toolsStorage(t.Context())(nil); got != "3 GB" || runs.Load() != 1 || walks.Load() != 1 {
			t.Fatalf("storage=%q runs=%d walks=%d, want 3 GB from one shared run and walk", got, runs.Load(), walks.Load())
		}
	})
}

func TestClassicToolsListBoundsAndCancelsBackgroundWork(t *testing.T) {
	for _, stage := range []string{"command", "walk"} {
		t.Run(stage, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				serverCtx, shutdown := context.WithCancel(t.Context())
				defer shutdown()
				c := newClassicToolsListCache(serverCtx)
				owner := buildTestWorkspaceLease(t)
				var started, cancelled, finished atomic.Int32
				unwind := make(chan struct{})
				block := func(ctx context.Context) {
					started.Add(1)
					<-ctx.Done()
					cancelled.Add(1)
					<-unwind // Cancellation need not free a worker immediately.
					finished.Add(1)
				}
				run := func(ctx context.Context) (string, string, bool, error) {
					if stage == "command" {
						block(ctx)
					}
					return "p", "{}", true, ctx.Err()
				}
				c.walkStorage = func(ctx context.Context, _ []byte) (string, error) {
					block(ctx)
					return "partial", nil
				}
				load := func(key byte) {
					go func() {
						entry, err := c.get(t.Context(), owner, classicToolsListTestKey(key), false, true, run)
						if err == nil {
							<-entry.storage.done
							if entry.storage.ok {
								t.Error("cancelled walk marked complete")
							}
						}
					}()
					synctest.Wait()
				}
				const limit = classicToolsListMaxEntries
				for i := range limit {
					load(byte(i))
				}
				load(limit)
				if started.Load() != limit || cancelled.Load() != 1 {
					t.Errorf("eviction: started=%d cancelled=%d", started.Load(), cancelled.Load())
				}
				c.invalidate()
				load(0)
				if started.Load() != limit || cancelled.Load() != limit {
					t.Errorf("invalidation: started=%d cancelled=%d", started.Load(), cancelled.Load())
				}
				close(unwind)
				synctest.Wait()
				shutdown()
				synctest.Wait()
				assertWorkspaceRefs(t, owner.generation, 1)
				if started.Load() != limit+1 || finished.Load() != limit+1 || len(c.workers) != 0 {
					t.Errorf("shutdown: started=%d finished=%d workers=%d", started.Load(), finished.Load(), len(c.workers))
				}
			})
		})
	}
}

func TestToolsListCommandHashSeparatesEffectiveTimeouts(t *testing.T) {
	s := &Server{workspaceDir: t.TempDir()}
	spec := &runner.DataSourceSpec{Path: "tools", TimeoutSeconds: 1}
	short := s.classicToolsListCommandHash("bundle", spec, runner.CommandContext{}, nil)
	spec.TimeoutSeconds = 10
	long := s.classicToolsListCommandHash("bundle", spec, runner.CommandContext{}, nil)
	if short == long {
		t.Fatal("different timeouts joined the same command")
	}
	spec.TimeoutSeconds = 0
	defaultTimeout := s.classicToolsListCommandHash("bundle", spec, runner.CommandContext{}, nil)
	spec.TimeoutSeconds = runner.DefaultDataSourceTimeout().Seconds()
	explicit := s.classicToolsListCommandHash("bundle", spec, runner.CommandContext{}, nil)
	if defaultTimeout != explicit {
		t.Fatal("equal effective timeouts should share a command")
	}
}
