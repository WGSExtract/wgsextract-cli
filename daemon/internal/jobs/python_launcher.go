package jobs

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"os/exec"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	defaultPythonTerminationGrace   = 500 * time.Millisecond
	defaultPythonTerminationTimeout = 2 * time.Second
	directChildPollInterval         = 10 * time.Millisecond
	minSafeKillPID                  = 2
	maxSafeKillPID                  = math.MaxInt32 // 0x7fffffff
)

var (
	probeDirectChildLiveness   = runner.ProbeDirectChildLiveness
	waitDirectChildWithoutReap = runner.WaitDirectChildWithoutReap
)

// IsSafeKillPID reports whether pid is strictly within [2, 0x7fffffff].
// Rejecting pid <= 1 prevents kill(0, sig), kill(-1, sig), and signalling PID 1;
// rejecting pid > math.MaxInt32 prevents 64-bit -> int32 pid_t wraparound.
func IsSafeKillPID(pid int) bool {
	return pid >= minSafeKillPID && pid <= maxSafeKillPID
}

// PythonLaunchOptions configures a hardened Python subprocess launch with
// daemon-secret env scrubbing, Python bin PATH prepending, process-group
// isolation, and bounded process-tree termination on cancellation/timeout.
type PythonLaunchOptions struct {
	// Executable is the Python interpreter path or name (defaults to python3 / python).
	Executable string
	// Args are the arguments passed to the Python interpreter.
	Args []string
	// Cwd is the optional working directory for the subprocess.
	Cwd string
	// Env is the optional base environment; when nil, os.Environ() is used.
	// In all cases, daemon-internal GFC_* variables are scrubbed and explicit
	// Python environment bin directories are prepended to PATH.
	Env []string
	// Stdin optionally provides fixed stdin bytes (ignored when StdinPipe is true).
	Stdin []byte
	// StdinPipe opens a writable stdin pipe on the returned HardenedPythonProcess.
	StdinPipe bool
	// CaptureStdout opens a readable stdout pipe on the returned HardenedPythonProcess.
	// When false, stdout is routed to os.DevNull.
	CaptureStdout bool
	// CaptureStderr opens a readable stderr pipe on the returned HardenedPythonProcess.
	// When false, stderr is routed to os.DevNull (or an internal exit-sentinel pipe
	// when CaptureStdout is also false).
	CaptureStderr bool
	// TerminationGrace is the SIGTERM-to-SIGKILL grace period on cancel/timeout.
	// Defaults to 500ms when <= 0.
	TerminationGrace time.Duration
	// TerminationTimeout bounds runner.TerminateProcessTree. Defaults to 2s when <= 0.
	TerminationTimeout time.Duration
	// TerminateTree optionally overrides runner.TerminateProcessTree (for tests).
	TerminateTree func(ctx context.Context, pid int, grace time.Duration) error
}

type procLifecycleState int

const (
	procRunning procLifecycleState = iota
	procTerminating
	procTerminated
	procReaping
)

// HardenedPythonProcess is a running Python subprocess isolated in its own OS
// process group (and Windows Job Object when supported) with automatic
// context-driven process-tree termination synchronized against reaping.
type HardenedPythonProcess struct {
	cmd              *exec.Cmd
	pid              int
	ctxDone          <-chan struct{}
	stdin            io.WriteCloser
	internalStdin    io.WriteCloser
	stdinDone        chan struct{}
	stdout           io.ReadCloser
	stderr           io.ReadCloser
	exitSentinel     io.ReadCloser
	exitSentinelDone chan struct{}
	treeHandle       *runner.ProcessTreeHandle
	grace            time.Duration
	termTimeout      time.Duration
	terminateTree    func(ctx context.Context, pid int, grace time.Duration) error

	watchStopOnce  sync.Once
	watchStopCh    chan struct{}
	watchDoneCh    chan struct{}
	closePipesOnce sync.Once

	// mu guards the process lifecycle state machine so Terminate() and cmd.Wait()
	// NEVER overlap: p.pid stays pinned (unreaped) for the entire duration of
	// Terminate(), and once Wait() transitions to procReaping, Terminate() can
	// never signal the numeric PID again.
	mu         sync.Mutex
	state      procLifecycleState
	termDoneCh chan struct{}
	termErr    error

	waitOnce sync.Once
	waitErr  error
}

// PID returns the OS process ID of the direct Python child.
func (p *HardenedPythonProcess) PID() int { return p.pid }

// Stdin returns the writable stdin pipe (nil unless PythonLaunchOptions.StdinPipe was true).
func (p *HardenedPythonProcess) Stdin() io.WriteCloser { return p.stdin }

// Stdout returns the readable stdout pipe (nil unless PythonLaunchOptions.CaptureStdout was true).
func (p *HardenedPythonProcess) Stdout() io.ReadCloser { return p.stdout }

// Stderr returns the readable stderr pipe (nil unless PythonLaunchOptions.CaptureStderr was true).
func (p *HardenedPythonProcess) Stderr() io.ReadCloser { return p.stderr }

// TerminateErr returns any error recorded by process-tree termination.
func (p *HardenedPythonProcess) TerminateErr() error {
	if p == nil {
		return nil
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.termErr
}

func interruptAndCloseReadPipe(r io.ReadCloser) {
	if r == nil {
		return
	}
	if dl, ok := r.(interface{ SetReadDeadline(time.Time) error }); ok {
		_ = dl.SetReadDeadline(time.Now())
	}
	_ = r.Close()
}

func interruptAndCloseWritePipe(w io.WriteCloser) {
	if w == nil {
		return
	}
	if dl, ok := w.(interface{ SetWriteDeadline(time.Time) error }); ok {
		_ = dl.SetWriteDeadline(time.Now())
	}
	_ = w.Close()
}

func (p *HardenedPythonProcess) closePipesOnTermination() {
	p.closePipesOnce.Do(func() {
		interruptAndCloseReadPipe(p.stdout)
		interruptAndCloseReadPipe(p.stderr)
		interruptAndCloseReadPipe(p.exitSentinel)
		interruptAndCloseWritePipe(p.internalStdin)
	})
}

// Terminate cleanly terminates the Python process and its full process tree
// (SIGTERM -> grace -> SIGKILL, plus Windows Job Object teardown when attached),
// enforcing 2 <= pid <= 0x7fffffff and synchronizing with Wait so numeric PIDs
// are never signaled after reaping begins. After tree teardown finishes, local
// pipe endpoints are interrupted and closed so a stubborn surviving descendant
// holding stdout/stderr open cannot hang callers past the deadline.
func (p *HardenedPythonProcess) Terminate() error {
	if p == nil {
		return nil
	}
	p.mu.Lock()
	switch p.state {
	case procReaping, procTerminated:
		err := p.termErr
		p.mu.Unlock()
		return err
	case procTerminating:
		ch := p.termDoneCh
		p.mu.Unlock()
		<-ch
		p.mu.Lock()
		err := p.termErr
		p.mu.Unlock()
		return err
	}
	p.state = procTerminating
	ch := make(chan struct{})
	p.termDoneCh = ch
	p.mu.Unlock()

	var errs []error
	termCtx, termCancel := context.WithTimeout(context.Background(), p.termTimeout)
	if p.treeHandle != nil {
		if err := p.treeHandle.Terminate(termCtx); err != nil {
			errs = append(errs, err)
		}
	}
	if IsSafeKillPID(p.pid) && p.terminateTree != nil {
		if err := p.terminateTree(termCtx, p.pid, p.grace); err != nil {
			// When a Windows Job Object already terminated the tree cleanly,
			// taskkill may report "not found"; surface errors when no Job Object
			// succeeded or when Job Object termination itself failed.
			if p.treeHandle == nil || len(errs) > 0 {
				errs = append(errs, err)
			}
		}
	}
	termCancel()

	termErr := errors.Join(errs...)
	// If tree termination returned an error while the direct child is still alive,
	// ensure the direct child is killed while p.pid is still pinned (before procReaping)
	// so cmd.Wait() cannot hang indefinitely, while still surfacing termErr.
	if termErr != nil && p.cmd != nil && p.cmd.Process != nil && IsSafeKillPID(p.pid) {
		_ = p.cmd.Process.Kill()
	}

	// Bounded local pipe-close fallback so a stubborn descendant holding inherited
	// stdout/stderr FDs can never block readers past termination.
	p.closePipesOnTermination()

	p.mu.Lock()
	p.termErr = termErr
	p.state = procTerminated
	close(ch)
	p.mu.Unlock()
	return termErr
}

// Wait reaps the Python subprocess and joins the cancellation watcher goroutine.
// Callers must finish reading from Stdout/Stderr pipes before calling Wait.
func (p *HardenedPythonProcess) Wait() error {
	p.waitOnce.Do(func() {
		// When neither stdout nor stderr was captured by the caller, wait for either
		// the internal exit sentinel (child + descendants closed stderr) or context
		// cancellation so p.pid stays pinned during any concurrent Terminate().
		if p.exitSentinelDone != nil {
			select {
			case <-p.exitSentinelDone:
			case <-p.ctxDone:
				_ = p.Terminate()
				<-p.exitSentinelDone
			}
		}

		// Wait for the direct child to exit WITHOUT reaping it (keeping p.pid
		// strictly pinned as a zombie against OS PID recycling while <-ctxDone
		// remains armed — including under ChildLivenessUnknown via waitid(WNOWAIT)
		// / WaitForSingleObject).
		p.waitForExitWhilePinned()

		// Synchronize with any in-flight Terminate() so cmd.Wait() NEVER reaps p.pid
		// while Terminate() is still signalling the process tree.
		p.mu.Lock()
		for p.state == procTerminating {
			ch := p.termDoneCh
			p.mu.Unlock()
			<-ch
			p.mu.Lock()
		}
		p.state = procReaping
		p.mu.Unlock()

		// Stop the context watcher goroutine and wait for it to exit BEFORE reaping.
		// Because p.state == procReaping, any concurrent or subsequent Terminate()
		// is strictly forbidden from signalling the numeric PID.
		p.watchStopOnce.Do(func() {
			close(p.watchStopCh)
		})
		<-p.watchDoneCh

		p.waitErr = p.cmd.Wait()
		if p.stdinDone != nil {
			interruptAndCloseWritePipe(p.internalStdin)
			<-p.stdinDone
		}
		if p.treeHandle != nil {
			_ = p.treeHandle.Close()
		}
	})
	return p.waitErr
}

func (p *HardenedPythonProcess) waitForExitWhilePinned() {
	if !IsSafeKillPID(p.pid) {
		return
	}
	for {
		p.mu.Lock()
		st := p.state
		p.mu.Unlock()
		if st != procRunning {
			return
		}
		switch probeDirectChildLiveness(p.pid) {
		case runner.ChildLivenessExited:
			return
		case runner.ChildLivenessUnknown:
			// Liveness probe is indeterminate (e.g. ps missing or /proc unreadable).
			// Block on a non-reaping kernel wait (waitid(P_PID, pid, WEXITED|WNOWAIT)
			// on Linux/macOS, WaitForSingleObject on Windows) so p.pid stays strictly
			// pinned (zombie, never reaped) while <-p.ctxDone remains armed.
			waitCh := make(chan error, 1)
			go func() {
				waitCh <- waitDirectChildWithoutReap(p.pid)
			}()
			select {
			case err := <-waitCh:
				if err != nil {
					// Fail closed: never assume the child exited or disable
					// cancellation when non-reaping wait fails; terminate the
					// process tree while p.pid is still pinned before reaping.
					_ = p.Terminate()
				}
				return
			case <-p.ctxDone:
				_ = p.Terminate()
				<-waitCh
				return
			}
		}
		timer := time.NewTimer(directChildPollInterval)
		select {
		case <-p.ctxDone:
			timer.Stop()
			_ = p.Terminate()
			return
		case <-timer.C:
		}
	}
}

// StartHardenedPython starts a Python subprocess using the shared hardened launch
// path: PlatformCommand translation, GFC_* environment scrubbing + Python bin PATH
// prepending, OS process-group isolation (and Windows Job Object attachment when
// supported), and bounded process-tree termination on context cancellation or timeout.
func StartHardenedPython(ctx context.Context, opts PythonLaunchOptions) (*HardenedPythonProcess, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	executable := strings.TrimSpace(opts.Executable)
	if executable == "" {
		if runtime.GOOS == "windows" {
			executable = "python"
		} else {
			executable = "python3"
		}
	}

	resolved, err := runner.ResolvePlatformCommand(ctx, executable, opts.Args)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	// Deliberately use exec.Command (not exec.CommandContext) so cancellation
	// terminates the full process group and descendant tree via TerminateProcessTree
	// instead of sending SIGKILL to the direct child PID alone.
	cmd := exec.Command(resolved.Executable, resolved.Args...)
	if opts.Cwd != "" {
		cmd.Dir = opts.Cwd
	}
	cmd.Env = pythonBridgeEnvWithDir(opts.Env, resolved.Executable, cmd.Dir)

	var (
		stdinPipe        io.WriteCloser
		internalStdin    io.WriteCloser
		stdoutPipe       io.ReadCloser
		stderrPipe       io.ReadCloser
		exitSentinelPipe io.ReadCloser
	)
	closePipes := func() {
		// exec.Cmd closes these child endpoints only when Start is attempted.
		// This cleanup also covers cancellation before Start.
		for _, endpoint := range []any{cmd.Stdin, cmd.Stdout, cmd.Stderr} {
			if closer, ok := endpoint.(io.Closer); ok {
				_ = closer.Close()
			}
		}
		if stdinPipe != nil {
			_ = stdinPipe.Close()
		}
		if internalStdin != nil {
			_ = internalStdin.Close()
		}
		if stdoutPipe != nil {
			_ = stdoutPipe.Close()
		}
		if stderrPipe != nil {
			_ = stderrPipe.Close()
		}
		if exitSentinelPipe != nil {
			_ = exitSentinelPipe.Close()
		}
	}

	if opts.StdinPipe {
		stdinPipe, err = cmd.StdinPipe()
		if err != nil {
			return nil, fmt.Errorf("create python stdin pipe: %w", err)
		}
	} else if len(opts.Stdin) > 0 {
		internalStdin, err = cmd.StdinPipe()
		if err != nil {
			return nil, fmt.Errorf("create python stdin pipe: %w", err)
		}
	}

	if opts.CaptureStdout {
		stdoutPipe, err = cmd.StdoutPipe()
		if err != nil {
			closePipes()
			return nil, fmt.Errorf("create python stdout pipe: %w", err)
		}
	}

	if opts.CaptureStderr {
		stderrPipe, err = cmd.StderrPipe()
		if err != nil {
			closePipes()
			return nil, fmt.Errorf("create python stderr pipe: %w", err)
		}
	} else if !opts.CaptureStdout {
		// Open an internal exit-sentinel pipe so Wait() can detect child exit
		// without calling cmd.Wait() early and unpinning p.pid during Terminate().
		exitSentinelPipe, err = cmd.StderrPipe()
		if err != nil {
			closePipes()
			return nil, fmt.Errorf("create python exit sentinel pipe: %w", err)
		}
	}

	if err := ctx.Err(); err != nil {
		closePipes()
		return nil, err
	}

	treeHandle, err := runner.StartProcessInTree(cmd, false)
	if err != nil {
		closePipes()
		return nil, err
	}

	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}

	var stdinDone chan struct{}
	if internalStdin != nil {
		stdinBytes := append([]byte(nil), opts.Stdin...)
		stdinDone = make(chan struct{})
		go func(dst io.WriteCloser, data []byte, done chan struct{}) {
			defer close(done)
			_, _ = io.Copy(dst, bytes.NewReader(data))
			_ = dst.Close()
		}(internalStdin, stdinBytes, stdinDone)
	}

	var exitSentinelDone chan struct{}
	if exitSentinelPipe != nil {
		exitSentinelDone = make(chan struct{})
		go func(src io.ReadCloser, done chan struct{}) {
			defer close(done)
			_, _ = io.Copy(io.Discard, src)
		}(exitSentinelPipe, exitSentinelDone)
	}

	grace := opts.TerminationGrace
	if grace <= 0 {
		grace = defaultPythonTerminationGrace
	}
	termTimeout := opts.TerminationTimeout
	if termTimeout <= 0 {
		termTimeout = defaultPythonTerminationTimeout
	}
	termFn := opts.TerminateTree
	if termFn == nil {
		termFn = runner.TerminateProcessTree
	}

	proc := &HardenedPythonProcess{
		cmd:              cmd,
		pid:              pid,
		ctxDone:          ctx.Done(),
		stdin:            stdinPipe,
		internalStdin:    internalStdin,
		stdinDone:        stdinDone,
		stdout:           stdoutPipe,
		stderr:           stderrPipe,
		exitSentinel:     exitSentinelPipe,
		exitSentinelDone: exitSentinelDone,
		treeHandle:       treeHandle,
		grace:            grace,
		termTimeout:      termTimeout,
		terminateTree:    termFn,
		watchStopCh:      make(chan struct{}),
		watchDoneCh:      make(chan struct{}),
	}

	go func() {
		defer close(proc.watchDoneCh)
		select {
		case <-ctx.Done():
			select {
			case <-proc.watchStopCh:
				return
			default:
			}
			_ = proc.Terminate()
		case <-proc.watchStopCh:
		}
	}()

	return proc, nil
}

// PythonRunOptions configures a bounded non-streaming hardened Python invocation.
type PythonRunOptions struct {
	Executable         string
	Args               []string
	Cwd                string
	Env                []string
	Stdin              []byte
	MaxStdoutBytes     int
	MaxStderrBytes     int
	TerminationGrace   time.Duration
	TerminationTimeout time.Duration
	TerminateTree      func(ctx context.Context, pid int, grace time.Duration) error
}

// PythonRunResult captures the bounded output, termination errors, and exit status
// of RunHardenedPython.
type PythonRunResult struct {
	Stdout          []byte
	Stderr          []byte
	StdoutTruncated bool
	StdoutErr       error
	TerminateErr    error
	WaitErr         error
}

type boundedBuffer struct {
	buf bytes.Buffer
	max int
}

func (b *boundedBuffer) Write(p []byte) (int, error) {
	if b.buf.Len() < b.max {
		rem := b.max - b.buf.Len()
		if len(p) <= rem {
			_, _ = b.buf.Write(p)
		} else {
			_, _ = b.buf.Write(p[:rem])
		}
	}
	return len(p), nil
}

// RunHardenedPython runs a Python subprocess through StartHardenedPython, collects
// bounded stdout/stderr, terminates the full process tree on cancel/timeout or
// oversized stdout, surfaces termination failures, and reaps the child before returning.
func RunHardenedPython(ctx context.Context, opts PythonRunOptions) (*PythonRunResult, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	innerCtx, innerCancel := context.WithCancel(ctx)
	defer innerCancel()

	captureStdout := opts.MaxStdoutBytes > 0
	captureStderr := opts.MaxStderrBytes > 0
	proc, err := StartHardenedPython(innerCtx, PythonLaunchOptions{
		Executable:         opts.Executable,
		Args:               opts.Args,
		Cwd:                opts.Cwd,
		Env:                opts.Env,
		Stdin:              opts.Stdin,
		CaptureStdout:      captureStdout,
		CaptureStderr:      captureStderr,
		TerminationGrace:   opts.TerminationGrace,
		TerminationTimeout: opts.TerminationTimeout,
		TerminateTree:      opts.TerminateTree,
	})
	if err != nil {
		return nil, err
	}

	var (
		res    PythonRunResult
		errBuf boundedBuffer
		errCh  chan struct{}
	)
	if captureStderr {
		errBuf.max = opts.MaxStderrBytes
		errCh = make(chan struct{})
		go func() {
			defer close(errCh)
			// Drain stderr completely while capping retained bytes so a verbose child
			// can never deadlock on a full stderr OS pipe buffer.
			_, _ = io.Copy(&errBuf, proc.Stderr())
		}()
	}

	if captureStdout {
		stdoutBuf, outErr := io.ReadAll(io.LimitReader(proc.Stdout(), int64(opts.MaxStdoutBytes)+1))
		if len(stdoutBuf) > opts.MaxStdoutBytes {
			res.StdoutTruncated = true
			res.Stdout = stdoutBuf[:opts.MaxStdoutBytes]
			innerCancel()
			// Complete synchronous process-tree termination BEFORE Wait() can reap
			// the direct child so an overflowing helper that exits immediately after
			// spawning a descendant cannot orphan that descendant.
			_ = proc.Terminate()
		} else {
			res.Stdout = stdoutBuf
			res.StdoutErr = outErr
		}
	}

	if errCh != nil {
		<-errCh
		res.Stderr = errBuf.buf.Bytes()
	}

	res.WaitErr = proc.Wait()
	res.TerminateErr = proc.TerminateErr()
	return &res, nil
}
