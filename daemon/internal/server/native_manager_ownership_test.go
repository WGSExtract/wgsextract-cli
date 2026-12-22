package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func ownershipManager(t *testing.T, spawner jobs.WorkerSpawner) (*jobs.Manager, jobs.ManagerOptions) {
	t.Helper()
	opts := testManagerOptions(t, jobs.ManagerOptions{JobsDir: filepath.Join(t.TempDir(), "jobs"), Spawner: spawner})
	manager, err := jobs.NewManager(opts)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = manager.Close(context.Background()) })
	return manager, opts
}

func assertStoreReleased(t *testing.T, opts jobs.ManagerOptions) {
	t.Helper()
	reopened, err := jobs.NewManager(opts)
	if err != nil {
		t.Fatalf("jobs store was not released: %v", err)
	}
	if err := reopened.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
}

func assertStoreHeld(t *testing.T, opts jobs.ManagerOptions) {
	t.Helper()
	reopened, err := jobs.NewManager(opts)
	if err == nil {
		_ = reopened.Close(context.Background())
		t.Fatal("active manager lost its store ownership")
	}
	want := fmt.Sprintf("another wgsextract server is using %s; stop it first", opts.JobsDir)
	if err.Error() != want {
		t.Fatalf("owner error = %v, want %q", err, want)
	}
}

func TestOwnedNativeManagerCloseCancelsOnceAndPreservesExternalManager(t *testing.T) {
	if os.Getenv("WGSE_TEST_SHUTDOWN_CHILD") == "1" {
		time.Sleep(time.Minute)
		return
	}
	started := make(chan struct{})
	var stopped atomic.Int32
	owned, ownedOpts := ownershipManager(t, &serverFakeSpawner{handler: func(jobs.WorkerLaunchSpec) jobs.WorkerProcess {
		return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, output io.Writer, cancel <-chan struct{}) int {
			close(started)
			// Ignore cooperative cancellation until the manager exhausts its grace.
			<-cancel
			stopped.Add(1)
			fmt.Fprintln(output, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
			return 130
		})
	}})
	external, externalOpts := ownershipManager(t, nil)
	srv, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	if err := srv.rebindNativeServices(owned, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := owned.Submit(jobs.SubmitRequest{Op: "tools/list", Kind: jobs.KindQuery, Params: map[string]any{}}); err != nil {
		t.Fatal(err)
	}
	<-started
	srv.UpdateNativeJobManager(external, false)
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	processStopped := make(chan struct{})
	child, err := srv.pm.Start(t.Context(), exe, []string{"-test.run=^" + t.Name() + "$"}, runner.RunOptions{
		Env:          append(os.Environ(), "WGSE_TEST_SHUTDOWN_CHILD=1"),
		OnTerminated: func() { close(processStopped) },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer child.Terminate(context.Background())
	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := srv.Close(); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	select {
	case <-processStopped:
	default:
		t.Fatal("Close returned before confirming process termination")
	}

	if got := stopped.Load(); got != 1 {
		t.Fatalf("worker stops = %d, want 1", got)
	}
	assertStoreReleased(t, ownedOpts)
	assertStoreHeld(t, externalOpts)
}

func ownershipWorkspace(t *testing.T, move func(*Server, WorkspaceMoveTarget) (string, error)) *Server {
	t.Helper()
	workspace := filepath.Join(t.TempDir(), "workspace")
	if err := os.MkdirAll(filepath.Join(workspace, "server", "jobs"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(workspace, "config.toml"), []byte("# test\n"), 0600); err != nil {
		t.Fatal(err)
	}
	manager, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: filepath.Join(workspace, "server", "jobs"), Allowed: []string{workspace}}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = manager.Close(context.Background()) })
	var srv *Server
	srv, err = New(Config{APIToken: testDesktopToken, WorkspaceDir: workspace, ConfigFilePath: filepath.Join(workspace, "config.toml"), NativeJobManager: manager,
		WorkspaceMoveFunc: func(_ context.Context, target WorkspaceMoveTarget, _ func(map[string]any)) (string, error) {
			return move(srv, target)
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	srv.SetListenPort(1234)
	t.Cleanup(func() { _ = srv.Close() })
	return srv
}

func moveOwnershipWorkspace(srv *Server, destination string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:1234/api/workspace-location/move", strings.NewReader(fmt.Sprintf(`{"folder":%q}`, destination)))
	req.RemoteAddr = "127.0.0.1:2345"
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	return rec
}

func TestOwnedNativeManagerRepeatedMoveAndFailedMove(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprintf("failure=%v", fail), func(t *testing.T) {
			srv := ownershipWorkspace(t, func(srv *Server, target WorkspaceMoveTarget) (string, error) {
				if fail {
					return "", errors.New("move fixture failure")
				}
				return "", os.Rename(srv.activeWorkspaceDir(), target.Folder)
			})
			for i := 0; i < 2; i++ {
				dest := filepath.Join(t.TempDir(), "moved")
				rec := moveOwnershipWorkspace(srv, dest)
				expected := `"type":"complete"`
				if fail {
					expected = "move fixture failure"
				}
				if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), expected) {
					t.Fatalf("move = %d %s", rec.Code, rec.Body.String())
				}
				current := srv.snapshotWorkspace().nativeJobs
				if current == nil {
					t.Fatal("move left no usable native manager")
				}
				t.Cleanup(func() { _ = current.Close(context.Background()) })
				assertStoreHeld(t, current.RelocateOptions("", ""))
			}
			opts := srv.snapshotWorkspace().nativeJobs.RelocateOptions("", "")
			if err := srv.Close(); err != nil {
				t.Fatal(err)
			}
			assertStoreReleased(t, opts)
		})
	}
}

func TestOwnedNativeManagerMoveFinishingAfterCloseDoesNotLeak(t *testing.T) {
	entered := make(chan struct{})
	release := make(chan struct{})
	srv := ownershipWorkspace(t, func(srv *Server, target WorkspaceMoveTarget) (string, error) {
		close(entered)
		<-release
		return "", os.Rename(srv.activeWorkspaceDir(), target.Folder)
	})
	destination := filepath.Join(t.TempDir(), "moved")
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- moveOwnershipWorkspace(srv, destination) }()
	<-entered
	if err := srv.Close(); err != nil {
		t.Fatal(err)
	}
	close(release)
	result := <-done
	if result.Code != http.StatusOK || !strings.Contains(result.Body.String(), "context canceled") {
		t.Fatalf("in-flight move = %d %s", result.Code, result.Body.String())
	}
	opts := testManagerOptions(t, jobs.ManagerOptions{JobsDir: filepath.Join(destination, "server", "jobs"), Allowed: []string{destination}})
	assertStoreReleased(t, opts)
}
