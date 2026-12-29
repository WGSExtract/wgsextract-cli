package server

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"testing"
	"testing/synctest"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestServerOperationReleasesAdmissionBeforeFollowingEvents(t *testing.T) {
	gate := make(chan struct{}, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/ops/inspect":
			if len(gate) != 1 {
				t.Error("submission must own admission")
			}
			_, _ = w.Write([]byte(`{"id":"job"}`))
		case "/v1/jobs/job/events":
			select {
			case gate <- struct{}{}:
				<-gate
			default:
				t.Error("event follower still owns workspace admission")
			}
		case "/v1/jobs/job":
			_, _ = w.Write([]byte(`{"status":"succeeded"}`))
		}
	}))
	defer upstream.Close()
	address, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	s := &Server{workspace: newWorkspaceGeneration(t.Context(), workspaceSnapshot{generation: 1, admissionGate: gate, upstream: address}), upstreamClient: upstream.Client()}
	ws := testWorkspaceLease(t, s.workspace).mustSnapshot()
	_, handled, err := s.dispatchServerOperation(t.Context(), ws, "inspect", nil, false, nil, "", nil, func(map[string]any) {})
	if !handled || err != nil {
		t.Fatalf("dispatch: handled=%v err=%v", handled, err)
	}
	if len(gate) != 0 {
		t.Fatal("admission not released")
	}
}

func TestWorkspaceOwnershipActionWait(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		gate := make(chan struct{}, 1)
		gate <- struct{}{}
		g := newWorkspaceGeneration(t.Context(), workspaceSnapshot{generation: 1, upstream: &url.URL{Scheme: "http", Host: "localhost"}, upstreamToken: "test", admissionGate: gate})
		s := &Server{workspace: g}
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		go func() {
			action := runner.ActionSpec{ServerOperation: map[string]any{"operation": "inspect"}}
			_, err := s.runActionPreferringServer(ctx, action, runner.CommandContext{}, "", 0, nil, nil, false, "", nil, func(map[string]any) {})
			if !errors.Is(err, errJobCancelled) {
				t.Errorf("admission: %v", err)
			}
		}()
		synctest.Wait()
		assertWorkspaceRefs(t, g, 1)
		cancel()
		synctest.Wait()
		assertWorkspaceRefs(t, g, 0)
	})
}

func TestWorkspaceOwnershipManagedAction(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})
	mgr := jobserver.NewManager(jobserver.Options{
		Spec: jobserver.Spec{
			Command:        runner.CommandSpec{Executable: exe, Arguments: []string{"-test.run=^TestHelperManagedUpstreamProcess$"}},
			StartupTimeout: 10 * time.Second,
		},
		BundleRoot:     root,
		UsersWorkspace: root,
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv:       map[string]string{"GO_WANT_MANAGED_UPSTREAM": "1"},
	})
	s, err := New(Config{WorkspaceDir: root, ProcessManager: pm, JobServerManager: mgr})
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	old := s.workspace
	owner, err := s.acquireActionWorkspace(t.Context(), s.bundleGeneration)
	if err != nil || owner == nil {
		t.Fatalf("managed action did not acquire a workspace: %v", err)
	}
	if owner.generation == old || owner.mustSnapshot().upstream == nil {
		t.Error("action did not switch to the managed server")
	}
	assertWorkspaceRefs(t, old, 0)
	assertWorkspaceRefs(t, owner.generation, 1)
	owner.Release()
	assertWorkspaceRefs(t, owner.generation, 0)
}
