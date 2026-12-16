package jobs

import (
	"bytes"
	"context"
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
	minSafeKillPID                  = 2
	maxSafeKillPID                  = math.MaxInt32 // 0x7fffffff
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
	// When false, stderr is routed to os.DevNull.
	CaptureStderr bool
	// TerminationGrace is the SIGTERM-to-SIGKILL grace period on cancel/timeout.
	// Defaults to 500ms when <= 0.
	TerminationGrace time.Duration
	// TerminationTimeout bounds runner.TerminateProcessTree. Defaults to 2s when <= 0.
	TerminationTimeout time.Duration
	// TerminateTree optionally overrides runner.TerminateProcessTree (for tests).
	TerminateTree func(ctx context.Context, pid int, grace time.Duration) error
}

// HardenedPythonProcess is a running Python subprocess isolated in its own OS
// process group with automatic context-driven process-tree termination.
type HardenedPythonProcess struct {
	cmd           *exec.Cmd
	pid           int
	stdin         io.WriteCloser
	stdout        io.ReadCloser
	stderr        io.ReadCloser
	grace         time.Duration
	termTimeout   time.Duration
	terminateTree func(ctx context.Context, pid int, grace time.Duration) error

	watchStopOnce sync.Once
	watchStopCh   chan struct{}
	watchDoneCh   chan struct{}

	termMu sync.Mutex
	reapMu sync.Mutex
	reaped bool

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

func (p *HardenedPythonProcess) isReaped() bool {
	p.reapMu.Lock()
	defer p.reapMu.Unlock()
	return p.reaped
}

// Terminate cleanly terminates the Python process and its full process tree
// (SIGTERM -> grace -> SIGKILL), enforcing 2 <= pid <= 0x7fffffff.
func (p *HardenedPythonProcess) Terminate() {
	if p == nil || !IsSafeKillPID(p.pid) {
		return
	}
	p.termMu.Lock()
	defer p.termMu.Unlock()
	if p.isReaped() {
		return
	}
	termCtx, termCancel := context.WithTimeout(context.Background(), p.termTimeout)
	_ = p.terminateTree(termCtx, p.pid, p.grace)
	termCancel()
}

// Wait reaps the Python subprocess and joins the cancellation watcher goroutine.
// Callers must finish reading from Stdout/Stderr pipes before calling Wait.
func (p *HardenedPythonProcess) Wait() error {
	p.waitOnce.Do(func() {
		p.waitErr = p.cmd.Wait()
		p.reapMu.Lock()
		p.reaped = true
		p.reapMu.Unlock()
		p.watchStopOnce.Do(func() {
			close(p.watchStopCh)
		})
		<-p.watchDoneCh
	})
	return p.waitErr
}

// StartHardenedPython starts a Python subprocess using the shared hardened launch
// path: PlatformCommand translation, GFC_* environment scrubbing + Python bin PATH
// prepending, OS process-group isolation, and bounded process-tree termination on
// context cancellation or timeout.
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

	resolved, err := runner.PlatformCommand(executable, opts.Args)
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
	runner.ConfigureProcessGroup(cmd, false)

	var (
		stdinPipe  io.WriteCloser
		stdoutPipe io.ReadCloser
		stderrPipe io.ReadCloser
	)
	closePipes := func() {
		if stdinPipe != nil {
			_ = stdinPipe.Close()
		}
		if stdoutPipe != nil {
			_ = stdoutPipe.Close()
		}
		if stderrPipe != nil {
			_ = stderrPipe.Close()
		}
	}

	if opts.StdinPipe {
		stdinPipe, err = cmd.StdinPipe()
		if err != nil {
			return nil, fmt.Errorf("create python stdin pipe: %w", err)
		}
	} else if len(opts.Stdin) > 0 {
		cmd.Stdin = bytes.NewReader(opts.Stdin)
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
	}

	if err := ctx.Err(); err != nil {
		closePipes()
		return nil, err
	}

	if err := cmd.Start(); err != nil {
		closePipes()
		return nil, err
	}

	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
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
		cmd:           cmd,
		pid:           pid,
		stdin:         stdinPipe,
		stdout:        stdoutPipe,
		stderr:        stderrPipe,
		grace:         grace,
		termTimeout:   termTimeout,
		terminateTree: termFn,
		watchStopCh:   make(chan struct{}),
		watchDoneCh:   make(chan struct{}),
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
			proc.Terminate()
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

// PythonRunResult captures the bounded output and exit status of RunHardenedPython.
type PythonRunResult struct {
	Stdout          []byte
	Stderr          []byte
	StdoutTruncated bool
	StdoutErr       error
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
// oversized stdout, and reaps the child before returning.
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
			_ = proc.Stdout().Close()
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
	return &res, nil
}
