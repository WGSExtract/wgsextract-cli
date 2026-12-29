package runner

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"runtime"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

const (
	defaultMaxOutputBytes   = 1 << 20 // 1 MiB
	defaultMaxErrorBytes    = 1 << 20 // 1 MiB
	defaultTerminationGrace = 3 * time.Second
	defaultExitDrain        = 200 * time.Millisecond
	defaultTreeExitPoll     = 50 * time.Millisecond
	terminationExitBudget   = 1 * time.Second
)

var (
	// ErrProcessCancelled indicates a managed child process was cancelled via context or Terminate.
	ErrProcessCancelled = errors.New("Process cancelled.")
	// ErrProcessManagerClosed indicates desktop shutdown has begun.
	ErrProcessManagerClosed = errors.New("Process manager is shutting down.")
	// ErrProcessTimedOut indicates a managed child process exceeded its configured timeout.
	ErrProcessTimedOut = errors.New("Process timed out.")
)

// ProcessManagerOptions configures a tracked ProcessManager.
type ProcessManagerOptions struct {
	MaxOutputBytes   int
	MaxErrorBytes    int
	TerminationGrace time.Duration
	ExitDrain        time.Duration
	TreeExitPoll     time.Duration
	// TerminateTree overrides OS process-tree termination (intended for unit tests).
	TerminateTree func(ctx context.Context, pid int, grace time.Duration) error
	// IsTreeAlive overrides OS process-group liveness probing (intended for unit tests).
	IsTreeAlive func(pid int) bool
	// PrepareWindowsAdmin overrides elevated Windows command staging (intended for unit tests).
	PrepareWindowsAdmin func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error)
}

// RunOptions configures a single managed child process execution.
type RunOptions struct {
	Cwd            string
	Env            []string
	Timeout        time.Duration
	MaxOutputBytes int
	MaxErrorBytes  int
	ShowWindow     bool
	// RequiresAdmin elevates the command on Windows via UAC or the scheduled-task admin broker.
	RequiresAdmin bool
	// ElevatedEnv specifies environment variables to export inside an elevated Windows launcher.
	ElevatedEnv map[string]string
	// Stdin optionally delivers bytes to the child's stdin pipe (then closes stdin),
	// useful for secret/bearer-token handoff without exposing tokens on argv/env.
	Stdin        []byte
	OnStdout     func(text string)
	OnStderr     func(text string)
	OnTerminated func()
}

// ProcessResult holds the bounded exit/output summary of a completed child process.
type ProcessResult struct {
	ExitCode        *int   `json:"exitCode"`
	Signal          string `json:"signal"`
	Stdout          string `json:"stdout"`
	Stderr          string `json:"stderr"`
	StdoutTruncated bool   `json:"stdoutTruncated"`
	StderrTruncated bool   `json:"stderrTruncated"`
}

// ProcessHandle represents a running managed child process.
type ProcessHandle struct {
	waitFn             func() (ProcessResult, error)
	exitedCh           <-chan struct{}
	terminateFn        func(ctx context.Context) error
	terminationStateFn func() string
	pid                int
}

// PID returns the OS process ID of the spawned direct child (0 if spawn failed).
func (h *ProcessHandle) PID() int {
	if h == nil {
		return 0
	}
	return h.pid
}

// TerminationState returns the current termination state ("", "pending", "confirmed", or "failed").
func (h *ProcessHandle) TerminationState() string {
	if h == nil || h.terminationStateFn == nil {
		return ""
	}
	return h.terminationStateFn()
}

// Wait blocks until the managed process settles and returns its bounded result or error.
func (h *ProcessHandle) Wait() (ProcessResult, error) {
	if h == nil || h.waitFn == nil {
		return ProcessResult{}, errors.New("invalid process handle")
	}
	return h.waitFn()
}

// Exited returns a channel that closes only once the child process (and its terminated
// process tree, when stopped) is confirmed gone.
func (h *ProcessHandle) Exited() <-chan struct{} {
	if h == nil || h.exitedCh == nil {
		ch := make(chan struct{})
		close(ch)
		return ch
	}
	return h.exitedCh
}

// Terminate requests process-tree termination and waits for it (retryable after failure).
// Success removes the process from active tracking; output draining continues independently.
func (h *ProcessHandle) Terminate(ctx context.Context) error {
	if h == nil || h.terminateFn == nil {
		return nil
	}
	return h.terminateFn(ctx)
}

// ProcessManager tracks managed child processes so cancel/shutdown terminates their entire
// process trees cleanly. Detached external launches (daemon/internal/opener) NEVER use
// ProcessManager and therefore stay strictly outside its kill list.
type ProcessManager struct {
	opts                 ProcessManagerOptions
	canConfirmTreeByLive bool
	mu                   sync.Mutex
	nextID               uint64
	active               map[uint64]func(context.Context) error
	launchMu             sync.RWMutex
	shutdownDeadline     atomic.Pointer[time.Time]
}

// NewProcessManager creates a ProcessManager with safe defaults.
func NewProcessManager(opts ProcessManagerOptions) *ProcessManager {
	if opts.MaxOutputBytes <= 0 {
		opts.MaxOutputBytes = defaultMaxOutputBytes
	}
	if opts.MaxErrorBytes <= 0 {
		opts.MaxErrorBytes = defaultMaxErrorBytes
	}
	if opts.TerminationGrace <= 0 {
		opts.TerminationGrace = defaultTerminationGrace
	}
	if opts.ExitDrain <= 0 {
		opts.ExitDrain = defaultExitDrain
	}
	if opts.TreeExitPoll <= 0 {
		opts.TreeExitPoll = defaultTreeExitPoll
	}
	canConfirm := opts.IsTreeAlive != nil || canConfirmTreeByLivenessPlatform
	if opts.TerminateTree == nil {
		opts.TerminateTree = TerminateProcessTree
	}
	if opts.IsTreeAlive == nil {
		opts.IsTreeAlive = IsProcessGroupAlive
	}
	return &ProcessManager{
		opts:                 opts,
		canConfirmTreeByLive: canConfirm,
		active:               make(map[uint64]func(context.Context) error),
	}
}

// ActiveCount returns the number of currently tracked child processes.
func (pm *ProcessManager) ActiveCount() int {
	pm.mu.Lock()
	defer pm.mu.Unlock()
	return len(pm.active)
}

// Run spawns a tracked child process and waits for completion, timeout, or cancellation.
func (pm *ProcessManager) Run(ctx context.Context, executable string, args []string, opts RunOptions) (ProcessResult, error) {
	handle, err := pm.Start(ctx, executable, args, opts)
	if err != nil {
		return ProcessResult{}, err
	}
	return handle.Wait()
}

// Start spawns a tracked child process in its own process group and returns a ProcessHandle.
func (pm *ProcessManager) Start(ctx context.Context, executable string, args []string, opts RunOptions) (*ProcessHandle, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, ErrProcessCancelled
	}

	if pm.shutdownDeadline.Load() != nil {
		return nil, ErrProcessManagerClosed
	}
	resolved, err := ResolvePlatformCommand(ctx, executable, args)
	if ctx.Err() != nil {
		return nil, ErrProcessCancelled
	}
	if err != nil {
		return nil, err
	}
	var elevatedArtifacts *WindowsAdminArtifacts
	if opts.RequiresAdmin && (runtime.GOOS == "windows" || pm.opts.PrepareWindowsAdmin != nil) {
		prepareFn := pm.opts.PrepareWindowsAdmin
		if prepareFn == nil {
			prepareFn = PrepareWindowsAdminCommandWithArtifacts
		}
		resolved, elevatedArtifacts, err = prepareFn(resolved, opts)
		if err != nil {
			return nil, err
		}
	}
	var elevatedCleanup func()
	if elevatedArtifacts != nil {
		elevatedCleanup = elevatedArtifacts.Cleanup
	}
	cleanupElevatedOnce := func() {
		if elevatedCleanup != nil {
			fn := elevatedCleanup
			elevatedCleanup = nil
			fn()
		}
	}
	if err := ctx.Err(); err != nil {
		cleanupElevatedOnce()
		return nil, ErrProcessCancelled
	}

	// Preparing an elevated launch can introduce a new interpreter wrapper.
	resolved, err = ResolvePlatformCommand(ctx, resolved.Executable, resolved.Args)
	if ctx.Err() != nil {
		cleanupElevatedOnce()
		return nil, ErrProcessCancelled
	}
	if err != nil {
		cleanupElevatedOnce()
		return nil, err
	}
	// Launches can overlap, but each must register before the shutdown snapshot.
	pm.launchMu.RLock()
	defer pm.launchMu.RUnlock()
	if pm.shutdownDeadline.Load() != nil {
		cleanupElevatedOnce()
		return nil, ErrProcessManagerClosed
	}
	// Deliberately use exec.Command (not exec.CommandContext) so we terminate the entire
	// process group cleanly with SIGTERM -> grace -> SIGKILL rather than SIGKILL on PID alone.
	cmd := exec.Command(resolved.Executable, resolved.Args...)
	if opts.Cwd != "" {
		cmd.Dir = opts.Cwd
	}
	if opts.Env != nil {
		cmd.Env = opts.Env
	}
	configureProcessGroup(cmd, opts.ShowWindow)

	var stdinPipe io.WriteCloser
	if len(opts.Stdin) > 0 {
		stdinPipe, err = cmd.StdinPipe()
		if err != nil {
			cleanupElevatedOnce()
			return nil, fmt.Errorf("create stdin pipe: %w", err)
		}
	} else {
		cmd.Stdin = nil
	}

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		if stdinPipe != nil {
			_ = stdinPipe.Close()
		}
		cleanupElevatedOnce()
		return nil, fmt.Errorf("create stdout pipe: %w", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		if stdinPipe != nil {
			_ = stdinPipe.Close()
		}
		_ = stdoutPipe.Close()
		cleanupElevatedOnce()
		return nil, fmt.Errorf("create stderr pipe: %w", err)
	}

	if err := cmd.Start(); err != nil {
		if stdinPipe != nil {
			_ = stdinPipe.Close()
		}
		cleanupElevatedOnce()
		return nil, err
	}

	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}

	if stdinPipe != nil {
		stdinBytes := append([]byte(nil), opts.Stdin...)
		go func() {
			_, _ = io.Copy(stdinPipe, bytes.NewReader(stdinBytes))
			_ = stdinPipe.Close()
		}()
	}

	maxOut := opts.MaxOutputBytes
	if maxOut <= 0 {
		maxOut = pm.opts.MaxOutputBytes
	}
	maxErr := opts.MaxErrorBytes
	if maxErr <= 0 {
		maxErr = pm.opts.MaxErrorBytes
	}

	stdoutStream := newCapturedStream(maxOut, opts.OnStdout)
	stderrStream := newCapturedStream(maxErr, opts.OnStderr)

	exitedCh := make(chan struct{})
	var confirmExitedOnce sync.Once
	confirmExited := func() {
		confirmExitedOnce.Do(func() {
			cleanupElevatedOnce()
			close(exitedCh)
		})
	}

	childExitedCh := make(chan struct{})
	pipesClosedCh := make(chan struct{})
	doneCh := make(chan struct{})

	type terminationAttempt struct {
		done chan struct{}
		err  error
	}
	var (
		stateMu          sync.Mutex
		terminationState string // "", "pending", "confirmed", "failed"
		attempt          *terminationAttempt
		stopReason       string // "", "cancelled", "timeout"
		waitErr          error
		exited           bool
		pipesClosed      bool
		finalResult      ProcessResult
		finalErr         error
		finished         bool
	)

	var trackID uint64
	removeActive := func() {
		if trackID == 0 {
			return
		}
		pm.mu.Lock()
		delete(pm.active, trackID)
		pm.mu.Unlock()
	}

	elevatedCancelActive := elevatedArtifacts != nil && elevatedArtifacts.CancelPath != ""

	var terminateFn func(context.Context) error
	watchFailedTreeExit := func() {
		if elevatedCancelActive && !elevatedArtifacts.ConfirmedCompleteOrNeverLaunched() {
			// Never treat unprivileged wrapper exit as confirmation that the elevated
			// process exited when neither a valid elevated exit code nor affirmative
			// proof that launch never occurred has been observed.
			return
		}
		if !pm.canConfirmTreeByLive {
			// On platforms without process-group liveness probing (Windows), a failed
			// tree kill cannot be assumed gone merely because the direct child exited.
			return
		}
		stateMu.Lock()
		shouldWatch := terminationState == "failed" && exited && pipesClosed && pid > 0
		stateMu.Unlock()
		if !shouldWatch {
			return
		}
		if !pm.opts.IsTreeAlive(pid) {
			removeActive()
			confirmExited()
			return
		}
		go func() {
			ticker := time.NewTicker(pm.opts.TreeExitPoll)
			defer ticker.Stop()
			for range ticker.C {
				stateMu.Lock()
				stillFailed := terminationState == "failed"
				stateMu.Unlock()
				if !stillFailed {
					return
				}
				if elevatedCancelActive && !elevatedArtifacts.ConfirmedCompleteOrNeverLaunched() {
					return
				}
				if !pm.opts.IsTreeAlive(pid) {
					removeActive()
					confirmExited()
					return
				}
			}
		}()
	}

	terminateFn = func(callCtx context.Context) error {
		if pid <= 0 {
			confirmExited()
			return nil
		}
		stateMu.Lock()
		canStart := attempt == nil ||
			(terminationState == "failed" && (!exited || !pm.canConfirmTreeByLive || pm.opts.IsTreeAlive(pid) || elevatedCancelActive))
		if !canStart {
			current := attempt
			ch := current.done
			stateMu.Unlock()
			select {
			case <-ch:
				stateMu.Lock()
				err := current.err
				stateMu.Unlock()
				return err
			case <-callCtx.Done():
				return callCtx.Err()
			}
		}
		terminationState = "pending"
		ch := make(chan struct{})
		current := &terminationAttempt{done: ch}
		attempt = current
		stateMu.Unlock()

		go func() {
			elevatedConfirmed := false
			var elevatedGrace time.Duration
			if elevatedCancelActive {
				_ = elevatedArtifacts.SignalCancel()
				elevatedGrace = elevatedArtifacts.CancelGrace
				if elevatedGrace <= 0 {
					elevatedGrace = defaultElevatedCancelGrace
				}
				elevatedConfirmed = pm.waitForElevatedCancel(elevatedArtifacts, childExitedCh, elevatedGrace)
				if !elevatedConfirmed && pm.shutdownDeadline.Load() != nil {
					// taskkill may itself run past the deadline. Record the missing
					// acknowledgement before attempting to stop the wrapper.
					fmt.Fprintf(os.Stderr, "wgsextractd: elevated request %s has not confirmed cancellation; keeping its records.\n", elevatedArtifacts.RequestID)
				}
			}

			elevatedWrapperAlreadyExited := false
			if elevatedArtifacts != nil {
				select {
				case <-childExitedCh:
					elevatedWrapperAlreadyExited = true
				default:
				}
			}

			grace := pm.opts.TerminationGrace
			if deadline := pm.shutdownDeadline.Load(); deadline != nil {
				grace = min(grace, max(0, time.Until(*deadline)-terminationExitBudget))
			}
			budget := pm.opts.TerminationGrace + terminationExitBudget
			if defaultTerminationGrace+terminationExitBudget > budget {
				budget = defaultTerminationGrace + terminationExitBudget
			}
			termCtx, termCancel := context.WithTimeout(context.Background(), budget)
			defer termCancel()

			var err error
			if !elevatedWrapperAlreadyExited || (pm.canConfirmTreeByLive && pm.opts.IsTreeAlive(pid)) {
				treeErrCh := make(chan error, 1)
				go func() {
					treeErrCh <- pm.opts.TerminateTree(termCtx, pid, grace)
				}()

				select {
				case err = <-treeErrCh:
					if err == nil {
						select {
						case <-childExitedCh:
						case <-termCtx.Done():
							err = fmt.Errorf("Timed out waiting for process %d to terminate.", pid)
						}
					}
				case <-termCtx.Done():
					err = fmt.Errorf("Timed out waiting for process %d to terminate.", pid)
				}
			}

			if elevatedCancelActive && !elevatedConfirmed {
				// Never promote killing the unprivileged wrapper to confirmed termination
				// when the elevated launcher/broker has not affirmatively published a valid exit code.
				err = errors.Join(err, fmt.Errorf("Elevated process %d did not confirm cancellation. Retained request %s.", pid, elevatedArtifacts.RequestID))
			}

			stateMu.Lock()
			if err == nil {
				terminationState = "confirmed"
				current.err = nil
				stateMu.Unlock()
				if opts.OnTerminated != nil {
					opts.OnTerminated()
				}
				// The active map is a kill list, not an output-drain barrier. As on
				// normal exit, untrack the confirmed-dead tree without closing its
				// streams; readers and Wait retain their existing drain lifecycle.
				removeActive()
				confirmExited()
			} else {
				terminationState = "failed"
				current.err = err
				stateMu.Unlock()
				watchFailedTreeExit()
			}
			close(ch)
		}()

		select {
		case <-ch:
			stateMu.Lock()
			err := current.err
			stateMu.Unlock()
			return err
		case <-callCtx.Done():
			return callCtx.Err()
		}
	}

	if pid > 0 {
		pm.mu.Lock()
		pm.nextID++
		trackID = pm.nextID
		pm.active[trackID] = terminateFn
		pm.mu.Unlock()
	}

	var (
		closeStopMonitorOnce sync.Once
		stopMonitorCh        = make(chan struct{})
	)
	closeStopMonitor := func() {
		closeStopMonitorOnce.Do(func() {
			close(stopMonitorCh)
		})
	}

	// Stream stdout and stderr concurrently until EOF (or closed).
	var pipesWG sync.WaitGroup
	pipesWG.Add(2)
	go func() {
		defer pipesWG.Done()
		defer stdoutPipe.Close()
		drainPipe(stdoutPipe, stdoutStream)
	}()
	go func() {
		defer pipesWG.Done()
		defer stderrPipe.Close()
		drainPipe(stderrPipe, stderrStream)
	}()
	go func() {
		pipesWG.Wait()
		stateMu.Lock()
		pipesClosed = true
		ex := exited
		ts := terminationState
		sr := stopReason
		stateMu.Unlock()
		// Pipe EOF alone does NOT mean the child exited (it may have closed/redirected stdout/stderr).
		// Only remove from active tracking or close Exited() once Process.Wait has confirmed exit
		// and, for elevated launches, elevated completion or non-launch is affirmatively proven.
		normalExit := ts == "" && sr == "" && (!elevatedCancelActive || (ctx.Err() == nil && elevatedArtifacts.ConfirmedCompleteOrNeverLaunched()))
		if ex && (normalExit || ts == "confirmed") {
			removeActive()
			confirmExited()
		} else if ts == "failed" {
			watchFailedTreeExit()
		}
		close(pipesClosedCh)
	}()

	finish := func() {
		stateMu.Lock()
		if finished {
			stateMu.Unlock()
			return
		}
		finished = true
		sr := stopReason
		we := waitErr
		stateMu.Unlock()

		stdoutStream.End()
		stderrStream.End()
		closeStopMonitor()

		if sr == "cancelled" {
			finalErr = ErrProcessCancelled
		} else if sr == "timeout" {
			secs := int(math.Max(1, math.Ceil(opts.Timeout.Seconds())))
			finalErr = fmt.Errorf("%w (after %d seconds)", ErrProcessTimedOut, secs)
		} else {
			res := ProcessResult{
				Stdout:          stdoutStream.Text(),
				Stderr:          stderrStream.Text(),
				StdoutTruncated: stdoutStream.Truncated(),
				StderrTruncated: stderrStream.Truncated(),
			}
			if we == nil {
				zero := 0
				res.ExitCode = &zero
			} else {
				var exitErr *exec.ExitError
				if errors.As(we, &exitErr) {
					sig := exitSignalName(exitErr)
					if sig != "" {
						res.Signal = sig
					} else {
						code := exitErr.ExitCode()
						res.ExitCode = &code
					}
				} else {
					finalErr = we
				}
			}
			finalResult = res
		}
		close(doneCh)
	}

	stopProcess := func(reason string) {
		stateMu.Lock()
		if reason == "timeout" && exited {
			stateMu.Unlock()
			return
		}
		if stopReason == "" {
			stopReason = reason
		}
		stateMu.Unlock()
		_ = terminateFn(context.Background())
		_ = stdoutPipe.Close()
		_ = stderrPipe.Close()
		finish()
	}

	var timeoutTimer *time.Timer
	if opts.Timeout > 0 {
		timeoutTimer = time.AfterFunc(opts.Timeout, func() {
			stopProcess("timeout")
		})
	}

	// Watch caller context cancellation.
	go func() {
		select {
		case <-ctx.Done():
			stopProcess("cancelled")
		case <-stopMonitorCh:
		}
	}()

	// Wait for direct child process exit (without holding pipes open indefinitely if descendants inherit them).
	go func() {
		// Wait on OS process directly so a descendant holding stdout/stderr open cannot block Process.Wait!
		ps, err := cmd.Process.Wait()
		var wErr error
		if err != nil {
			wErr = err
		} else if ps != nil && !ps.Success() {
			wErr = &exec.ExitError{ProcessState: ps}
		}

		stateMu.Lock()
		waitErr = wErr
		exited = true
		if timeoutTimer != nil {
			timeoutTimer.Stop()
		}
		ts := terminationState
		sr := stopReason
		stateMu.Unlock()
		close(childExitedCh)

		if ts == "" && sr == "" {
			if elevatedCancelActive && ctx.Err() != nil {
				return
			}
			if !elevatedCancelActive || elevatedArtifacts.ConfirmedCompleteOrNeverLaunched() {
				removeActive()
				confirmExited()
			}
		} else if ts == "failed" {
			watchFailedTreeExit()
		}

		if sr != "" {
			return
		}

		// Wait briefly for stdout/stderr pipes to drain; if a detached descendant keeps pipes open,
		// finish after ExitDrain so callers do not hang forever.
		drainTimer := time.NewTimer(pm.opts.ExitDrain)
		select {
		case <-pipesClosedCh:
			drainTimer.Stop()
		case <-drainTimer.C:
			_ = stdoutPipe.Close()
			_ = stderrPipe.Close()
		}
		if timeoutTimer != nil {
			timeoutTimer.Stop()
		}
		closeStopMonitor()
		finish()
	}()

	return &ProcessHandle{
		pid:      pid,
		exitedCh: exitedCh,
		waitFn: func() (ProcessResult, error) {
			<-doneCh
			return finalResult, finalErr
		},
		terminateFn: terminateFn,
		terminationStateFn: func() string {
			stateMu.Lock()
			defer stateMu.Unlock()
			return terminationState
		},
	}, nil
}

// Shutdown prevents new launches and reserves time to kill wrappers even when
// an elevated cancellation was already pending before desktop shutdown.
func (pm *ProcessManager) Shutdown(ctx context.Context) error {
	deadline, ok := ctx.Deadline()
	if !ok {
		deadline = time.Now().Add(defaultTerminationGrace + terminationExitBudget)
	}
	pm.launchMu.Lock()
	pm.shutdownDeadline.CompareAndSwap(nil, &deadline)
	pm.launchMu.Unlock()
	return pm.TerminateAll(ctx)
}

// TerminateAll stops all currently tracked child processes concurrently and waits for them.
func (pm *ProcessManager) TerminateAll(ctx context.Context) error {
	if ctx == nil {
		ctx = context.Background()
	}
	pm.mu.Lock()
	fns := make([]func(context.Context) error, 0, len(pm.active))
	for _, fn := range pm.active {
		fns = append(fns, fn)
	}
	pm.mu.Unlock()

	if len(fns) == 0 {
		return nil
	}
	var (
		wg       sync.WaitGroup
		errMu    sync.Mutex
		firstErr error
	)
	for _, fn := range fns {
		wg.Add(1)
		go func(terminate func(context.Context) error) {
			defer wg.Done()
			if err := terminate(ctx); err != nil {
				errMu.Lock()
				if firstErr == nil {
					firstErr = err
				}
				errMu.Unlock()
			}
		}(fn)
	}
	wg.Wait()
	return firstErr
}

func drainPipe(r io.Reader, dst *capturedStream) {
	buf := make([]byte, 16*1024)
	for {
		n, err := r.Read(buf)
		if n > 0 {
			dst.Write(buf[:n])
		}
		if err != nil {
			return
		}
	}
}

type capturedStream struct {
	mu      sync.Mutex
	buf     *TailBuffer
	pending []byte
	onText  func(string)
	closed  bool
}

func newCapturedStream(limit int, onText func(string)) *capturedStream {
	return &capturedStream{
		buf:    NewTailBuffer(limit),
		onText: onText,
	}
}

func (s *capturedStream) Write(chunk []byte) {
	s.mu.Lock()
	if s.closed || len(chunk) == 0 {
		s.mu.Unlock()
		return
	}
	_, _ = s.buf.Write(chunk)
	var emit string
	if s.onText != nil {
		combined := append(s.pending, chunk...)
		validEnd := completeUTF8Prefix(combined)
		if validEnd > 0 {
			emit = string(combined[:validEnd])
		}
		if validEnd < len(combined) {
			s.pending = append(s.pending[:0], combined[validEnd:]...)
		} else {
			s.pending = s.pending[:0]
		}
	}
	cb := s.onText
	s.mu.Unlock()
	if emit != "" && cb != nil {
		cb(emit)
	}
}

func (s *capturedStream) End() {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	var emit string
	if s.onText != nil && len(s.pending) > 0 {
		emit = string(s.pending)
		s.pending = nil
	}
	cb := s.onText
	s.mu.Unlock()
	if emit != "" && cb != nil {
		cb(emit)
	}
}

func (s *capturedStream) Text() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Text()
}

func (s *capturedStream) Truncated() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Truncated()
}

// completeUTF8Prefix returns the byte index ending the last complete UTF-8 rune,
// preserving up to 3 trailing incomplete UTF-8 lead/continuation bytes for the next chunk.
func completeUTF8Prefix(b []byte) int {
	n := len(b)
	if n == 0 {
		return 0
	}
	// Walk back at most 3 bytes to check if the tail is an incomplete UTF-8 sequence.
	checkStart := n - 3
	if checkStart < 0 {
		checkStart = 0
	}
	for i := n - 1; i >= checkStart; i-- {
		if utf8.RuneStart(b[i]) {
			if utf8.FullRune(b[i:]) {
				return n
			}
			return i
		}
	}
	return n
}
