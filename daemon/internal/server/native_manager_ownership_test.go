package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func ownershipManager(t *testing.T, spawner jobs.WorkerSpawner, cancelGrace ...time.Duration) (*jobs.Manager, jobs.ManagerOptions) {
	t.Helper()
	opts := testManagerOptions(t, jobs.ManagerOptions{JobsDir: filepath.Join(t.TempDir(), "jobs"), Spawner: spawner})
	if len(cancelGrace) > 0 {
		opts.CancelGrace = cancelGrace[0]
	}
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
				owner := acquireTestWorkspace(t, srv)
				current := owner.mustSnapshot().nativeJobs
				if current == nil {
					t.Fatal("move left no usable native manager")
				}
				t.Cleanup(func() { _ = current.Close(context.Background()) })
				assertStoreHeld(t, current.RelocateOptions("", ""))
				owner.Release()
			}
			opts := acquireTestWorkspace(t, srv).mustSnapshot().nativeJobs.RelocateOptions("", "")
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

func TestDesktopShutdownAfterWorkspaceMove(t *testing.T) {
	started := make(chan struct{})
	forced := make(chan struct{})
	original, opts := ownershipManager(t, &serverFakeSpawner{handler: func(jobs.WorkerLaunchSpec) jobs.WorkerProcess {
		return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, _ io.Writer, terminate <-chan struct{}) int {
			close(started)
			// Ignore the cooperative cancel message and exercise forced termination.
			<-terminate
			close(forced)
			return 130
		})
	}}, time.Second)
	// Keep room for slow real process teardown without raising the five-second
	// bound. TestDesktopShutdownSharesDeadlineWithCallerManager covers the full
	// four-second production deadline under a controlled clock.
	workspace := filepath.Dir(opts.JobsDir)
	destination := filepath.Join(t.TempDir(), "moved")
	bundle := t.TempDir()
	settings := t.TempDir()
	if err := os.Mkdir(filepath.Join(bundle, "scripts"), 0700); err != nil {
		t.Fatal(err)
	}
	for path, body := range map[string]string{
		filepath.Join(settings, "settings.json"): `{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}`,
		filepath.Join(bundle, "manifest.json"):   `{"id":"shutdown-test","displayName":"Shutdown test","setup":{"steps":[{"id":"setup","kind":"setupScript","value":"scripts/setup.sh"}]},"pages":[{"id":"main","title":"Main","sections":[]}]}`,
		filepath.Join(bundle, "scripts", "setup.sh"): `#!/bin/sh
echo $$ > "$WGSEXTRACT_GUI_USERS_WORKSPACE/setup.pid"
echo ready
exec /bin/sleep 30
`,
		filepath.Join(bundle, "scripts", "setup.ps1"): `[IO.File]::WriteAllText((Join-Path $env:WGSEXTRACT_GUI_USERS_WORKSPACE 'setup.pid'), [string]$PID)
Write-Output 'ready'
Start-Sleep -Seconds 30
`,
	} {
		if err := os.WriteFile(path, []byte(body), 0700); err != nil {
			t.Fatal(err)
		}
	}
	shutdown := make(chan struct{})
	srv := newBundleAssetTestServer(t, Config{
		APIToken:                   testDesktopToken,
		APITokenInjectedByLauncher: true,
		NativeJobManager:           original,
		WorkspaceDir:               workspace,
		BundleRoot:                 bundle,
		AppSupportDir:              settings,
		AppSettingsFilePath:        filepath.Join(settings, "settings.json"),
		WorkspaceMoveFunc: func(_ context.Context, target WorkspaceMoveTarget, _ func(map[string]any)) (string, error) {
			return "", os.Rename(workspace, target.Folder)
		},
		OnShutdown: func() { close(shutdown) },
	})
	httpServer := httptest.NewServer(srv.Handler())
	defer httpServer.Close()
	srv.SetListenPort(httpServer.Listener.Addr().(*net.TCPAddr).Port)
	post := func(route, body string) *http.Response {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, httpServer.URL+route, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		req.Header.Set("Content-Type", "application/json")
		resp, err := httpServer.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { resp.Body.Close() })
		if resp.StatusCode != http.StatusOK {
			data, _ := io.ReadAll(resp.Body)
			t.Fatalf("%s: %s: %s", route, resp.Status, data)
		}
		return resp
	}
	move := post("/api/workspace-location/move", fmt.Sprintf(`{"folder":%q}`, destination))
	if data, err := io.ReadAll(move.Body); err != nil || !strings.Contains(string(data), `"type":"complete"`) {
		t.Fatalf("move = %s, %v", data, err)
	}
	moved := acquireTestWorkspace(t, srv).mustSnapshot().nativeJobs
	if moved == nil || moved == original {
		t.Fatal("workspace did not reopen with a new manager")
	}
	job, err := moved.Submit(jobs.SubmitRequest{Op: "tools/list", Kind: jobs.KindQuery, Params: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	<-started
	stream := post("/api/setup/stream", `{"automatic":true}`)
	defer stream.Body.Close()
	// Wait for setup itself to report readiness. A cold shell launch is not
	// part of the desktop shutdown budget.
	events := json.NewDecoder(stream.Body)
	for {
		var event runner.SetupEvent
		if err := events.Decode(&event); err != nil {
			t.Fatalf("waiting for setup readiness: %v", err)
		}
		if event.Type == "complete" {
			t.Fatal("setup exited before reporting readiness")
		}
		if event.Type == "output" && event.Stream == "stdout" {
			break
		}
	}
	data, err := os.ReadFile(filepath.Join(destination, "setup.pid"))
	if err != nil {
		t.Fatal(err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		t.Fatal(err)
	}
	if pid <= 1 || runner.ProbeDirectChildLiveness(pid) != runner.ChildLivenessRunning {
		t.Fatalf("setup not running: pid %d", pid)
	}
	start := time.Now()
	post("/api/shutdown", `{}`)
	<-shutdown
	done := make(chan error, 1)
	go func() { done <- srv.ShutdownDesktop(httpServer.Config, original) }()
	<-srv.ServerContext().Done()
	// A request already accepted on an open connection must not launch another step.
	late := httptest.NewRequest(http.MethodPost, httpServer.URL+"/api/setup/stream", strings.NewReader(`{"automatic":true}`))
	late.RemoteAddr = "127.0.0.1:2345"
	late.Header.Set(auth.APITokenHeader, testDesktopToken)
	late.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, late)
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), `"code":"server_stopped"`) {
		t.Errorf("late setup: %d %s", rec.Code, rec.Body.String())
	}
	<-forced
	if runner.ProbeDirectChildLiveness(pid) != runner.ChildLivenessExited {
		t.Error("setup still running when the moved manager exhausted its grace")
	}
	if err := <-done; err != nil {
		t.Errorf("shutdown: %v", err)
	}
	elapsed := time.Since(start)
	t.Logf("desktop shutdown after move: %s", elapsed)
	if elapsed >= 5*time.Second {
		t.Errorf("shutdown took %s; desktop would have killed the daemon", elapsed)
	}
	if runner.ProbeDirectChildLiveness(pid) != runner.ChildLivenessExited {
		t.Error("setup process survived shutdown")
	}
	reopened, err := jobs.NewManager(moved.RelocateOptions("", ""))
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close(context.Background())
	if ids := reopened.RecoveredIDs(); len(ids) != 0 {
		t.Fatalf("unfinished jobs recovered on restart: %v", ids)
	}
	snapshot, err := reopened.Get(job.ID())
	if err != nil {
		t.Fatal(err)
	}
	if jobErr := snapshot.Error(); snapshot.Status() != jobs.StatusInterrupted || jobErr == nil || jobErr.Code == nil || *jobErr.Code != "server_stopped" {
		t.Fatalf("job after restart: %+v", snapshot.Record())
	}
	log, _, err := reopened.ReadLog(job.ID(), 0, 4096)
	if err != nil || !strings.Contains(string(log), "Job: "+job.ID()+"\nOperation: tools/list") {
		t.Fatalf("job log after restart: %q, %v", log, err)
	}
}

func TestDesktopShutdownSharesDeadlineWithCallerManager(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		slowManager := func() *jobs.Manager {
			started := make(chan struct{})
			mgr, _ := ownershipManager(t, &serverFakeSpawner{handler: func(jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, _ io.Writer, terminate <-chan struct{}) int {
					close(started)
					<-terminate
					return 130
				})
			}})
			if _, err := mgr.Submit(jobs.SubmitRequest{Op: "tools/list", Kind: jobs.KindQuery, Params: map[string]any{}}); err != nil {
				t.Fatal(err)
			}
			<-started
			return mgr
		}
		caller, owned := slowManager(), slowManager()
		srv := newBundleAssetTestServer(t, Config{APIToken: testDesktopToken})
		if err := srv.rebindNativeServices(owned, nil); err != nil {
			t.Fatal(err)
		}
		start := time.Now()
		if err := srv.ShutdownDesktop(&http.Server{}, caller); err != nil {
			t.Fatal(err)
		}
		if elapsed := time.Since(start); elapsed != 4*time.Second {
			t.Fatalf("two independent manager closures took %s, want one four-second grace period", elapsed)
		}
		assertStoreReleased(t, caller.RelocateOptions("", ""))
		assertStoreReleased(t, owned.RelocateOptions("", ""))
	})
}
