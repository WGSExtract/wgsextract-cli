package server

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestReferenceProbeConfirmsColdSnapshotInBackground(t *testing.T) {
	cache := newReferenceProbeCache()
	owner := buildTestWorkspaceLease(t)
	paths := referenceWatchedPaths{ConfigPath: filepath.Join(t.TempDir(), "config.toml")}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if _, err := cache.getOrProbe(ctx, owner, paths.ConfigPath, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		return referenceProbeSnapshot{StatusJSON: json.RawMessage(`"first"`), Paths: paths}, nil
	}); err != nil {
		t.Fatal(err)
	}
	entered, release := make(chan struct{}), make(chan struct{})
	defer close(release)
	probe := func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		close(entered)
		<-release
		return referenceProbeSnapshot{StatusJSON: json.RawMessage(`"confirmed"`), Paths: paths}, nil
	}
	got, err := cache.getOrProbe(ctx, owner, paths.ConfigPath, false, probe)
	if err != nil || string(got.StatusJSON) != `"first"` {
		t.Fatalf("second request waited for confirmation: %s, %v", got.StatusJSON, err)
	}
	select {
	case <-entered:
	case <-ctx.Done():
		t.Fatal("confirmation did not start")
	}
	got, err = cache.getOrProbe(ctx, owner, paths.ConfigPath, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		t.Error("duplicate confirmation")
		return referenceProbeSnapshot{}, nil
	})
	if err != nil || string(got.StatusJSON) != `"first"` {
		t.Fatalf("concurrent request waited: %s, %v", got.StatusJSON, err)
	}
}

func waitReferenceConfirmation(t *testing.T, cache *referenceProbeCache) {
	t.Helper()
	cache.mu.Lock()
	flight := cache.flight
	cache.mu.Unlock()
	if flight != nil {
		select {
		case <-flight.done:
		case <-time.After(3 * time.Second):
			t.Fatal("confirmation did not finish")
		}
	}
}

func TestReferenceConfirmationReplacesOrDropsSnapshot(t *testing.T) {
	for _, outcome := range []string{"stable", "changed", "error"} {
		t.Run(outcome, func(t *testing.T) {
			cfg := filepath.Join(t.TempDir(), "config.toml")
			if err := os.WriteFile(cfg, []byte("before"), 0o600); err != nil {
				t.Fatal(err)
			}
			cache := newReferenceProbeCache()
			owner := buildTestWorkspaceLease(t)
			paths := referenceWatchedPaths{ConfigPath: cfg}
			probe := func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
				return referenceProbeSnapshot{StatusJSON: json.RawMessage(`"first"`), Paths: paths}, nil
			}
			if _, err := cache.getOrProbe(context.Background(), owner, cfg, false, probe); err != nil {
				t.Fatal(err)
			}
			_, err := cache.getOrProbe(context.Background(), owner, cfg, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
				if outcome == "error" {
					return referenceProbeSnapshot{}, &auth.HTTPError{Message: "injected"}
				}
				if outcome == "changed" {
					if err := os.WriteFile(cfg, []byte("after confirmation started"), 0o600); err != nil {
						return referenceProbeSnapshot{}, &auth.HTTPError{Message: err.Error()}
					}
				}
				return referenceProbeSnapshot{StatusJSON: json.RawMessage(`"confirmed"`), Paths: paths}, nil
			})
			if err != nil {
				t.Fatal(err)
			}
			waitReferenceConfirmation(t, cache)
			cache.mu.Lock()
			defer cache.mu.Unlock()
			if outcome == "stable" {
				if !cache.hasSnap || cache.needsConfirmation || string(cache.snap.StatusJSON) != `"confirmed"` {
					t.Fatal("stable confirmation not published")
				}
			} else if cache.hasSnap {
				t.Fatal("failed confirmation retained snapshot")
			}
		})
	}
}

func TestToolsKeyUsesWorkerPath(t *testing.T) {
	dir := t.TempDir()
	py := filepath.Join(dir, "python")
	paths := toolsWatchedPaths{PythonBin: py, PythonBinDir: dir}
	var workerPath string
	for _, entry := range jobs.PythonBridgeEnv(nil, py) {
		k, v, ok := strings.Cut(entry, "=")
		if ok && strings.EqualFold(k, "PATH") {
			workerPath = v
		}
	}
	got := computeToolsCacheKey(0, 0, false, paths)
	if got.PathDirsHash != hashPathDirs(workerPath) {
		t.Fatal("tools fingerprint excludes worker PATH directories")
	}
}

func TestReferenceProbeDoesNotCacheAcrossMutation(t *testing.T) {
	cfg := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(cfg, []byte("before"), 0o600); err != nil {
		t.Fatal(err)
	}
	cache := newReferenceProbeCache()
	owner := buildTestWorkspaceLease(t)
	calls := 0
	probe := func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		calls++
		if calls == 2 {
			if err := os.WriteFile(cfg, []byte("changed during inventory"), 0o600); err != nil {
				return referenceProbeSnapshot{}, &auth.HTTPError{Message: err.Error()}
			}
		}
		return referenceProbeSnapshot{Paths: referenceWatchedPaths{ConfigLayers: []string{cfg}}}, nil
	}
	for i := 0; i < 3; i++ {
		if _, err := cache.getOrProbeLayers(context.Background(), owner, []string{cfg}, i == 1, probe); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 3 {
		t.Fatalf("probe calls=%d, want 3", calls)
	}
}

func TestToolsProbeDoesNotCacheAcrossMutation(t *testing.T) {
	cache := newToolsProbeCache()
	owner := buildTestWorkspaceLease(t)
	key := toolsCacheKey{}
	calls := 0
	keyFn := func(uint64) toolsCacheKey { return key }
	for i := 0; i < 2; i++ {
		_, err := cache.getOrProbe(context.Background(), owner, false, false, keyFn, func(workspaceSnapshot) (json.RawMessage, bool, error) {
			calls++
			key.WorkspaceGen++
			return json.RawMessage(`{}`), true, nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	if calls != 2 {
		t.Fatalf("probe calls = %d, want 2", calls)
	}
}

func TestReferenceProbeDoesNotJoinDifferentLayers(t *testing.T) {
	cache := &referenceProbeCache{}
	owner := buildTestWorkspaceLease(t)
	entered, release := make(chan struct{}), make(chan struct{})
	defer close(release)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go cache.getOrProbeLayers(ctx, owner, []string{"old"}, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		close(entered)
		<-release
		return referenceProbeSnapshot{}, nil
	})
	select {
	case <-entered:
	case <-time.After(3 * time.Second):
		t.Fatal("reference probe did not enter")
	}
	ctx2, cancel2 := context.WithTimeout(context.Background(), time.Second)
	defer cancel2()
	_, err := cache.getOrProbeLayers(ctx2, owner, []string{"old", "new"}, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		return referenceProbeSnapshot{}, nil
	})
	if err != nil {
		t.Fatalf("different layers joined the old probe: %v", err)
	}
}
