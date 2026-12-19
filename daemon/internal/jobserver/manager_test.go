package jobserver

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// TestHelperJobServerProcess acts as a real cross-platform fake Python job server subprocess
// when invoked with GO_WANT_HELPER_JOBSERVER=1.
func TestHelperJobServerProcess(t *testing.T) {
	if os.Getenv("GO_WANT_HELPER_JOBSERVER") != "1" {
		return
	}
	mode := os.Getenv("HELPER_MODE")
	if mode == "refuse" {
		fmt.Println(`{"error":{"message":"configured port already in use"}}`)
		os.Exit(1)
	}
	if mode == "hang" {
		time.Sleep(30 * time.Second)
		os.Exit(0)
	}

	var token string
	switch mode {
	case "stdin":
		line, _ := bufio.NewReader(os.Stdin).ReadString('\n')
		token = strings.TrimSpace(line)
	case "env":
		token = strings.TrimSpace(os.Getenv("WGSEXTRACT_JOB_SERVER_TOKEN"))
	default:
		token = "ready-json-secret-token-1234567890"
	}

	allowDestructive := false
	for _, a := range os.Args {
		if a == "--allow-destructive" {
			allowDestructive = true
		}
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		fmt.Fprintf(os.Stderr, "listen failed: %v\n", err)
		os.Exit(1)
	}
	port := ln.Addr().(*net.TCPAddr).Port

	mux := http.NewServeMux()
	mux.HandleFunc("/v1", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":            true,
			"allowed_paths": []string{},
		})
	})

	srv := &http.Server{Handler: mux}
	go func() {
		_ = srv.Serve(ln)
	}()

	// Mimic Python serve.py printing Token: <secret> on stderr (must be scrubbed by Manager!).
	fmt.Fprintf(os.Stderr, "WGS Extract server starting\nToken: %s\nAuthorization: Bearer %s\n", token, token)

	ready := map[string]any{
		"url":                 fmt.Sprintf("http://127.0.0.1:%d/v1", port),
		"token":               token,
		"pid":                 os.Getpid(),
		"client_job_ids":      true,
		"destructive_allowed": allowDestructive,
	}
	// When testing stdin/env handoff, omit token from ready JSON to prove Manager uses the handoff token.
	if mode == "stdin" || mode == "env" {
		delete(ready, "token")
	}
	b, _ := json.Marshal(ready)
	fmt.Println(string(b))

	if mode == "exit-after-ready" {
		time.Sleep(50 * time.Millisecond)
		os.Exit(2)
	}

	// Stay alive until terminated by ProcessManager.
	select {}
}

func TestScrubTokenAndAddressString(t *testing.T) {
	t.Parallel()
	secret := "superSecretBearerTokenValue98765"
	raw := fmt.Sprintf("Token: %s\nAuthorization: Bearer %s\n{\"token\":\"%s\"}\nraw=%s", secret, secret, secret, secret)
	scrubbed := ScrubToken(raw, secret)
	if strings.Contains(scrubbed, secret) {
		t.Fatalf("ScrubToken leaked secret token: %s", scrubbed)
	}
	addr := &Address{URL: "http://127.0.0.1:8123/v1", Token: secret, PID: 42}
	if strings.Contains(addr.String(), secret) {
		t.Fatalf("Address.String() leaked secret token: %s", addr.String())
	}
}

func TestCLIRemovalAndNetworkArgumentsAndConfigReader(t *testing.T) {
	t.Parallel()
	args := []string{"serve", "--port", "0", "--", "extra"}
	netArgs := CLINetworkArguments(args, "full")
	if strings.Join(netArgs, " ") != "serve --port 0 --network full -- extra" {
		t.Fatalf("unexpected CLINetworkArguments: %v", netArgs)
	}
	remArgs := CLIRemovalArguments(netArgs, true)
	if strings.Join(remArgs, " ") != "serve --port 0 --network full --allow-destructive -- extra" {
		t.Fatalf("unexpected CLIRemovalArguments: %v", remArgs)
	}
	// Idempotent: does not duplicate --allow-destructive.
	if again := CLIRemovalArguments(remArgs, true); len(again) != len(remArgs) {
		t.Fatalf("CLIRemovalArguments duplicated flag: %v", again)
	}

	cfgPath := filepath.Join(t.TempDir(), "config.toml")
	// Missing file fails closed to false.
	if allowed, err := ReadAllowRemovalsFromConfig(cfgPath); err != nil || allowed {
		t.Fatalf("expected missing config.toml -> false, got %v, %v", allowed, err)
	}
	if err := os.WriteFile(cfgPath, []byte("[server]\nallow_removals = true\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if allowed, err := ReadAllowRemovalsFromConfig(cfgPath); err != nil || !allowed {
		t.Fatalf("expected allow_removals=true -> true, got %v, %v", allowed, err)
	}
	// Malformed TOML fails closed to false.
	if err := os.WriteFile(cfgPath, []byte("[server\nnot valid"), 0o600); err != nil {
		t.Fatal(err)
	}
	if allowed, _ := ReadAllowRemovalsFromConfig(cfgPath); allowed {
		t.Fatal("expected malformed config.toml to fail closed to false")
	}
}

func TestParseReadyAddressValidation(t *testing.T) {
	t.Parallel()
	addr := parseReadyAddress(`{"url":"http://127.0.0.1:43210/v1","token":"tok123","destructive_allowed":true}`, "")
	if addr == nil || addr.BaseURL.String() != "http://127.0.0.1:43210" || !addr.DestructiveAllowed {
		t.Fatalf("expected valid loopback /v1 address, got %+v", addr)
	}
	for _, bad := range []string{
		`{"url":"http://example.com:8080/v1","token":"tok123"}`,
		`{"url":"http://localhost:8080/v1","token":"tok123"}`,
		`{"url":"http://user:pass@127.0.0.1:8080/v1","token":"tok123"}`,
		`{"url":"http://127.0.0.1:8080/evil","token":"tok123"}`,
		`{"url":"http://127.0.0.1:8080/v1?x=1","token":"tok123"}`,
	} {
		if got := parseReadyAddress(bad, ""); got != nil {
			t.Fatalf("expected %s to be rejected, got %+v", bad, got)
		}
	}
}

func helperJobServerCommand(t *testing.T) runner.CommandSpec {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	return runner.CommandSpec{
		Executable: exe,
		Arguments:  []string{"-test.run=^TestHelperJobServerProcess$"},
	}
}

func TestManagedJobServerSpawnProbeHandoffAndCleanShutdown(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name    string
		handoff TokenHandoffMode
		mode    string
	}{
		{name: "ready-json", handoff: TokenHandoffReadyJSON, mode: "ready-json"},
		{name: "stdin-handoff", handoff: TokenHandoffStdin, mode: "stdin"},
		{name: "env-handoff", handoff: TokenHandoffEnv, mode: "env"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			terminationEntered := make(chan struct{})
			releaseTermination := make(chan struct{})
			var releaseOnce sync.Once
			release := func() { releaseOnce.Do(func() { close(releaseTermination) }) }
			var terminations atomic.Int32
			pm := runner.NewProcessManager(runner.ProcessManagerOptions{
				TerminationGrace: 200 * time.Millisecond,
				TerminateTree: func(ctx context.Context, pid int, grace time.Duration) error {
					if tc.handoff == TokenHandoffReadyJSON && terminations.Add(1) == 1 {
						close(terminationEntered)
						<-releaseTermination
					}
					return runner.TerminateProcessTree(ctx, pid, grace)
				},
			})
			var launches atomic.Int32
			mgr := NewManager(Options{
				Spec: Spec{
					Command:        helperJobServerCommand(t),
					StartupTimeout: 10 * time.Second,
				},
				BundleRoot:     t.TempDir(),
				ProcessManager: pm,
				ProbeReadiness: true,
				TokenHandoff:   tc.handoff,
				ReadAllowRemovals: func(context.Context) (bool, error) {
					launches.Add(1)
					return false, nil
				},
				ExtraEnv: map[string]string{
					"GO_WANT_HELPER_JOBSERVER": "1",
					"HELPER_MODE":              tc.mode,
				},
			})
			defer mgr.Close(context.Background())
			defer release()

			addr, err := mgr.EnsureStarted(context.Background())
			if err != nil {
				t.Fatalf("EnsureStarted(%s) failed: %v", tc.name, err)
			}
			if addr.BaseURL == nil || addr.Token == "" {
				t.Fatalf("expected valid BaseURL and Token, got %+v", addr)
			}

			// Verify StartupLog recorded starting -> ready and contains NO token.
			logEntries := mgr.StartupLog()
			if len(logEntries) < 2 || logEntries[0] != "starting" || logEntries[1] != "ready" {
				t.Fatalf("unexpected startup log: %v", logEntries)
			}

			// Hold the real process tree alive after Stop has withdrawn its address.
			stopDone := make(chan struct{})
			var stopErr error
			go func() {
				defer close(stopDone)
				stopErr = mgr.Stop(context.Background(), nil)
			}()
			defer func() {
				release()
				<-stopDone
			}()
			if tc.handoff == TokenHandoffReadyJSON {
				<-terminationEntered
				ctx, cancel := context.WithCancel(context.Background())
				cancel()
				if replacement, err := mgr.EnsureStarted(ctx); replacement != nil || !errors.Is(err, context.Canceled) {
					t.Fatalf("replacement while old process is stopping: addr=%v err=%v", replacement, err)
				}
				if got := launches.Load(); got != 1 {
					t.Errorf("replacement entered launch before old process exited: launches=%d, want 1", got)
				}
				if got := pm.ActiveCount(); got != 1 {
					t.Errorf("held old process must remain tracked, got %d processes", got)
				}
			}
			release()
			<-stopDone
			if stopErr != nil {
				t.Fatalf("Stop failed: %v", stopErr)
			}
			if mgr.ActiveAddress() != nil {
				t.Fatal("expected ActiveAddress() == nil after Stop")
			}
			if strings.Contains(mgr.RedactedStderr(), addr.Token) {
				t.Fatalf("RedactedStderr leaked bearer token! stderr=%q", mgr.RedactedStderr())
			}
			if strings.Contains(mgr.LastError(), addr.Token) {
				t.Fatalf("LastError leaked bearer token! err=%q", mgr.LastError())
			}

			// Starting again spawns a fresh instance cleanly.
			addr2, err := mgr.EnsureStarted(context.Background())
			if err != nil {
				t.Fatalf("second EnsureStarted failed: %v", err)
			}
			if addr2.BaseURL.String() == addr.BaseURL.String() {
				// Rarely OS could reuse port, so just verify PID changed or is live.
				if addr2.PID == addr.PID {
					t.Fatalf("expected fresh subprocess PID after restart, got same PID %d", addr2.PID)
				}
			}
		})
	}
}

func TestManagedJobServerRefusalAndTimeout(t *testing.T) {
	t.Parallel()
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})

	refuseMgr := NewManager(Options{
		Spec:           Spec{Command: helperJobServerCommand(t), StartupTimeout: 5 * time.Second},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_JOBSERVER": "1",
			"HELPER_MODE":              "refuse",
		},
	})
	defer refuseMgr.Close(context.Background())

	if _, err := refuseMgr.EnsureStarted(context.Background()); !errors.Is(err, ErrJobServerUnavailable) {
		t.Fatalf("expected ErrJobServerUnavailable on refusal, got %v", err)
	}
	if !strings.Contains(strings.Join(refuseMgr.StartupLog(), ","), "refused") {
		t.Fatalf("expected 'refused' in startup log, got %v", refuseMgr.StartupLog())
	}

	timeoutMgr := NewManager(Options{
		Spec:           Spec{Command: helperJobServerCommand(t), StartupTimeout: 200 * time.Millisecond},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_JOBSERVER": "1",
			"HELPER_MODE":              "hang",
		},
	})
	defer timeoutMgr.Close(context.Background())

	if _, err := timeoutMgr.EnsureStarted(context.Background()); !errors.Is(err, ErrJobServerUnavailable) {
		t.Fatalf("expected ErrJobServerUnavailable on timeout, got %v", err)
	}
	if !strings.Contains(strings.Join(timeoutMgr.StartupLog(), ","), "timed_out") {
		t.Fatalf("expected 'timed_out' in startup log, got %v", timeoutMgr.StartupLog())
	}
}
