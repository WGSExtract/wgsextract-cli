package runner

import (
	"context"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestProcessManagerConfirmedTerminationUntracksBeforePipeDrain(t *testing.T) {
	for _, terminateAll := range []bool{false, true} {
		name := "Terminate"
		if terminateAll {
			name = "TerminateAll"
		}
		t.Run(name, func(t *testing.T) {
			pm := NewProcessManager(ProcessManagerOptions{ExitDrain: 10 * time.Second})
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			stdoutReady := make(chan struct{})
			stderrReady := make(chan struct{})
			releaseOutput := make(chan struct{})
			unblock := sync.OnceFunc(func() { close(releaseOutput) })
			defer unblock()
			var stdoutOnce, stderrOnce sync.Once
			var outputMu sync.Mutex
			var stdoutText, stderrText string
			var terminated atomic.Int32
			exe, args := "/bin/sh", []string{"-c", "printf 'stdout-tail\\n'; printf 'stderr-tail\\n' >&2; exec sleep 30"}
			if runtime.GOOS == "windows" {
				exe, args = "cmd.exe", []string{"/c", "echo stdout-tail& echo stderr-tail>&2& ping -n 30 127.0.0.1 >nul"}
			}
			handle, err := pm.Start(context.Background(), exe, args, RunOptions{
				// Controlled scheduling model: hold both drain goroutines in their
				// output callbacks until termination and its active-count assertion.
				OnStdout: func(text string) {
					stdoutOnce.Do(func() { close(stdoutReady) })
					<-releaseOutput
					outputMu.Lock()
					stdoutText += text
					outputMu.Unlock()
				},
				OnStderr: func(text string) {
					stderrOnce.Do(func() { close(stderrReady) })
					<-releaseOutput
					outputMu.Lock()
					stderrText += text
					outputMu.Unlock()
				},
				OnTerminated: func() { terminated.Add(1) },
			})
			if err != nil {
				t.Fatal(err)
			}
			defer func() {
				unblock()
				_ = handle.Terminate(context.Background())
				handle.Wait()
			}()
			for _, ready := range []<-chan struct{}{stdoutReady, stderrReady} {
				select {
				case <-ready:
				case <-ctx.Done():
					t.Fatal("child output did not reach both readers")
				}
			}
			terminate := handle.Terminate
			if terminateAll {
				terminate = pm.TerminateAll
			}
			// Concurrent callers must share confirmation without double callbacks
			// or leaving an entry behind when either completion is observed.
			results := make(chan error, 2)
			for range 2 {
				go func() { results <- terminate(ctx) }()
			}
			for range 2 {
				if err := <-results; err != nil {
					t.Fatalf("%s: %v", name, err)
				}
				if got := pm.ActiveCount(); got != 0 {
					t.Errorf("confirmed termination returned before untracking: ActiveCount=%d", got)
				}
			}
			if handle.TerminationState() != "confirmed" || terminated.Load() != 1 {
				t.Fatalf("termination state=%q, callbacks=%d", handle.TerminationState(), terminated.Load())
			}
			select {
			case <-handle.Exited():
			default:
				t.Fatal("successful termination did not confirm exit")
			}

			// Removing the kill-list entry must not close streams or discard the
			// output already being delivered to readers and the bounded result.
			unblock()
			res, err := handle.Wait()
			if err != nil {
				t.Fatal(err)
			}
			outputMu.Lock()
			defer outputMu.Unlock()
			for _, output := range []struct {
				name     string
				captured string
				streamed string
			}{
				{"stdout-tail", res.Stdout, stdoutText},
				{"stderr-tail", res.Stderr, stderrText},
			} {
				if strings.TrimSpace(output.captured) != output.name {
					t.Errorf("captured output=%q, want %q", output.captured, output.name)
				}
				if strings.TrimSpace(output.streamed) != output.name {
					t.Errorf("streamed output=%q, want %q", output.streamed, output.name)
				}
			}
		})
	}
}
