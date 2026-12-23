package jobs

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os/exec"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	// DefaultMaxProtocolLineBytes bounds any single JSONL line read from worker stdout
	// so a runaway/corrupt line cannot OOM the daemon while still accommodating rich result manifests.
	DefaultMaxProtocolLineBytes = 4 << 20 // 4 MiB
	protocolReadBufSize         = 64 * 1024
)

// WorkerRequest is the exact single-line JSON request written to worker.py stdin,
// matching Job.worker_request() in src/wgsextract_cli/server/job_record.py.
type WorkerRequest struct {
	Op                   string         `json:"op"`
	WorkspaceLease       *string        `json:"workspace_lease"`
	Params               map[string]any `json:"params"`
	ConversionEvidence   map[string]any `json:"conversion_evidence"`
	ApprovedDownloadPlan *string        `json:"approved_download_plan"`
	ApprovedOnlineOnly   []string       `json:"approved_online_only"`
	Config               *string        `json:"config"`
	WorkspaceDir         *string        `json:"workspace_dir,omitempty"`
	WorkingCopyOverrides map[string]any `json:"working_copy_overrides"`
	Debug                bool           `json:"debug"`
	Allowed              []string       `json:"allowed"`
	LogInvocation        bool           `json:"log_invocation"`
	Card                 *bool          `json:"card"`
}

// MarshalLine encodes req as a single compact JSON line terminated with '\n',
// ensuring non-nil maps/slices match Python's worker.py expectations and empty
// WorkspaceLease strings are normalized to JSON null.
func (req WorkerRequest) MarshalLine() ([]byte, error) {
	if req.WorkspaceLease != nil && *req.WorkspaceLease == "" {
		req.WorkspaceLease = nil
	}
	if req.Params == nil {
		req.Params = map[string]any{}
	}
	if req.ApprovedOnlineOnly == nil {
		req.ApprovedOnlineOnly = []string{}
	}
	if req.WorkingCopyOverrides == nil {
		req.WorkingCopyOverrides = map[string]any{}
	}
	raw, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	return append(raw, '\n'), nil
}

// WorkerEvent is a parsed JSONL frame from worker.py stdout.
type WorkerEvent struct {
	Event      string
	Progress   *JobProgress
	Invocation *JobInvocation
	Result     map[string]any
	LogMessage string
}

// ParseWorkerLine parses a single JSONL line emitted by worker.py.
// Returns (event, true) for recognized structured worker events; returns (_, false) for
// non-JSON, malformed, or non-event lines which must be written verbatim to the job log.
func ParseWorkerLine(line []byte) (WorkerEvent, bool) {
	trimmed := bytes.TrimSpace(line)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return WorkerEvent{}, false
	}

	var envelope map[string]json.RawMessage
	if err := json.Unmarshal(trimmed, &envelope); err != nil || envelope == nil {
		return WorkerEvent{}, false
	}
	rawEvent, hasEvent := envelope["event"]
	if !hasEvent {
		return WorkerEvent{}, false
	}
	var eventName string
	if err := json.Unmarshal(rawEvent, &eventName); err != nil || eventName == "" {
		return WorkerEvent{}, false
	}

	switch eventName {
	case "progress":
		var p JobProgress
		if err := json.Unmarshal(trimmed, &p); err != nil {
			return WorkerEvent{}, false
		}
		p.BytesPerSecond = validBytesPerSecond(p.BytesPerSecond)
		return WorkerEvent{
			Event:    "progress",
			Progress: &p,
		}, true

	case "result":
		rawRes, ok := envelope["result"]
		if !ok || bytes.Equal(bytes.TrimSpace(rawRes), []byte("null")) {
			return WorkerEvent{Event: "result"}, true
		}
		dec := json.NewDecoder(bytes.NewReader(rawRes))
		dec.UseNumber()
		var res map[string]any
		if err := dec.Decode(&res); err != nil {
			return WorkerEvent{}, false
		}
		return WorkerEvent{
			Event:  "result",
			Result: res,
		}, true

	case "invocation":
		rawInv, ok := envelope["invocation"]
		if !ok || bytes.Equal(bytes.TrimSpace(rawInv), []byte("null")) {
			return WorkerEvent{Event: "invocation"}, true
		}
		var inv JobInvocation
		if err := json.Unmarshal(rawInv, &inv); err != nil {
			return WorkerEvent{}, false
		}
		return WorkerEvent{
			Event:      "invocation",
			Invocation: &inv,
		}, true

	case "log":
		var msg string
		if rawMsg, ok := envelope["message"]; ok {
			_ = json.Unmarshal(rawMsg, &msg)
		} else if rawLine, ok := envelope["line"]; ok {
			_ = json.Unmarshal(rawLine, &msg)
		}
		return WorkerEvent{
			Event:      "log",
			LogMessage: msg,
		}, true

	default:
		// Forward-compatible: unknown event names with valid JSON envelope are ignored without crashing.
		return WorkerEvent{Event: eventName}, true
	}
}

// ReadWorkerStream reads JSONL lines from r until EOF using a bounded line reader that
// safely drains oversized lines without OOMing or aborting subsequent events.
// Structured events invoke onEvent; non-JSON/malformed lines and oversized warnings invoke onRawLine.
func ReadWorkerStream(r io.Reader, maxLineBytes int, onEvent func(WorkerEvent), onRawLine func(string)) error {
	if maxLineBytes <= 0 {
		maxLineBytes = DefaultMaxProtocolLineBytes
	}
	bufSize := protocolReadBufSize
	if maxLineBytes < bufSize {
		bufSize = maxLineBytes
	}
	if bufSize < 256 {
		bufSize = 256
	}
	br := bufio.NewReaderSize(r, bufSize)

	var acc bytes.Buffer
	for {
		acc.Reset()
		oversized := false
		var readErr error

		for {
			chunk, err := br.ReadSlice('\n')
			if !oversized {
				if acc.Len()+len(chunk) > maxLineBytes {
					oversized = true
					acc.Reset()
				} else if len(chunk) > 0 {
					_, _ = acc.Write(chunk)
				}
			}
			if err == nil {
				break
			}
			if errors.Is(err, bufio.ErrBufferFull) {
				continue
			}
			readErr = err
			break
		}

		if oversized {
			if onRawLine != nil {
				onRawLine(fmt.Sprintf("WGS Extract: omitted oversized worker stdout line (> %d bytes).\n", maxLineBytes))
			}
		} else if acc.Len() > 0 {
			lineBytes := acc.Bytes()
			if ev, ok := ParseWorkerLine(lineBytes); ok {
				if onEvent != nil {
					onEvent(ev)
				}
			} else if onRawLine != nil {
				onRawLine(string(lineBytes))
			}
		}

		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				return nil
			}
			return readErr
		}
	}
}

// WorkerLaunchSpec carries all parameters required to launch a job worker process.
type WorkerLaunchSpec struct {
	JobID   string
	Request WorkerRequest
	Stderr  io.Writer
	Cwd     string
	Env     []string
}

// WorkerProcess abstracts a running worker (real OS subprocess or in-process test fake).
type WorkerProcess interface {
	PID() int
	Stdin() io.WriteCloser
	Stdout() io.ReadCloser
	Wait() (exitCode int, signalName string, err error)
	Terminate(ctx context.Context, grace time.Duration) error
}

// WorkerSpawner launches a WorkerProcess for a job. Injectable for unit and protocol tests.
type WorkerSpawner interface {
	Spawn(ctx context.Context, spec WorkerLaunchSpec) (WorkerProcess, error)
}

// ExecWorkerSpawner spawns the real worker.py (or any configured executable/args)
// isolated in its own OS process group via daemon/internal/runner.
type ExecWorkerSpawner struct {
	Executable    string
	ResolvePython func() (executable string, extraEnv []string, err error)
	Args          []string
	Cwd           string
	Env           []string
	// TerminateTree optionally overrides runner.TerminateProcessTree (for tests).
	TerminateTree func(ctx context.Context, pid int, grace time.Duration) error
}

// Spawn starts the worker subprocess in its own process group with stdin/stdout control pipes
// and stderr routed to spec.Stderr (the bounded job log).
func (s *ExecWorkerSpawner) Spawn(ctx context.Context, spec WorkerLaunchSpec) (WorkerProcess, error) {
	if ctx != nil && ctx.Err() != nil {
		return nil, ctx.Err()
	}
	executable := s.Executable
	resolvedEnv := s.Env
	args := s.Args
	if executable == "" && s.ResolvePython != nil {
		dynExe, dynEnv, resolveErr := s.ResolvePython()
		if resolveErr != nil {
			return nil, resolveErr
		}
		if dynExe != "" {
			executable = dynExe
			if resolvedEnv == nil && dynEnv != nil {
				resolvedEnv = dynEnv
			}
			if len(args) == 0 {
				args = []string{"-m", "wgsextract_cli.server.worker"}
			}
		}
	}
	if executable == "" {
		executable = "python3"
		if len(args) == 0 {
			args = []string{"-m", "wgsextract_cli.server.worker"}
		}
	}
	resolved, err := runner.ResolvePlatformCommand(ctx, executable, args)
	if err != nil {
		return nil, err
	}

	cmd := exec.Command(resolved.Executable, resolved.Args...)
	if spec.Cwd != "" {
		cmd.Dir = spec.Cwd
	} else if s.Cwd != "" {
		cmd.Dir = s.Cwd
	}
	if spec.Env != nil {
		cmd.Env = pythonBridgeEnvWithDir(spec.Env, resolved.Executable, cmd.Dir)
	} else if resolvedEnv != nil {
		cmd.Env = pythonBridgeEnvWithDir(resolvedEnv, resolved.Executable, cmd.Dir)
	} else {
		cmd.Env = pythonBridgeEnvWithDir(nil, resolved.Executable, cmd.Dir)
	}
	runner.ConfigureProcessGroup(cmd, false)

	stdinPipe, err := cmd.StdinPipe()
	if err != nil {
		return nil, fmt.Errorf("create worker stdin pipe: %w", err)
	}
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdinPipe.Close()
		return nil, fmt.Errorf("create worker stdout pipe: %w", err)
	}
	var stderrPipe io.ReadCloser
	if spec.Stderr != nil {
		stderrPipe, err = cmd.StderrPipe()
		if err != nil {
			_ = stdinPipe.Close()
			_ = stdoutPipe.Close()
			return nil, fmt.Errorf("create worker stderr pipe: %w", err)
		}
	}

	if err := cmd.Start(); err != nil {
		_ = stdinPipe.Close()
		_ = stdoutPipe.Close()
		if stderrPipe != nil {
			_ = stderrPipe.Close()
		}
		return nil, err
	}

	var stderrDone chan struct{}
	if stderrPipe != nil {
		stderrDone = make(chan struct{})
		go func(dst io.Writer, src io.ReadCloser, done chan struct{}) {
			defer close(done)
			defer src.Close()
			_, _ = io.Copy(dst, src)
		}(spec.Stderr, stderrPipe, stderrDone)
	}

	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}
	termFn := s.TerminateTree
	if termFn == nil {
		termFn = runner.TerminateProcessTree
	}

	return &execWorkerProcess{
		cmd:           cmd,
		pid:           pid,
		stdin:         stdinPipe,
		stdout:        stdoutPipe,
		stderrPipe:    stderrPipe,
		stderrDone:    stderrDone,
		terminateTree: termFn,
	}, nil
}

const stderrDrainGraceAfterExit = 2 * time.Second

type execWorkerProcess struct {
	cmd           *exec.Cmd
	pid           int
	stdin         io.WriteCloser
	stdout        io.ReadCloser
	stderrPipe    io.ReadCloser
	stderrDone    chan struct{}
	terminateTree func(ctx context.Context, pid int, grace time.Duration) error

	waitOnce   sync.Once
	exitCode   int
	signalName string
	waitErr    error
}

func (p *execWorkerProcess) PID() int              { return p.pid }
func (p *execWorkerProcess) Stdin() io.WriteCloser { return p.stdin }
func (p *execWorkerProcess) Stdout() io.ReadCloser { return p.stdout }

func (p *execWorkerProcess) Wait() (int, string, error) {
	p.waitOnce.Do(func() {
		// Reap via Process.Wait directly so an escaped descendant holding stdout/stderr open
		// cannot block reaping, then join our managed stderr copier with a tight bound so final
		// diagnostics are flushed before the caller closes the job log.
		ps, err := p.cmd.Process.Wait()
		p.drainStderrBounded()
		if err != nil {
			p.exitCode = -1
			p.waitErr = err
			return
		}
		if ps == nil {
			p.exitCode = 0
			return
		}
		if ps.Success() {
			p.exitCode = 0
			return
		}
		exitErr := &exec.ExitError{ProcessState: ps}
		if sig := runner.ExitSignalName(exitErr); sig != "" {
			p.signalName = sig
			p.exitCode = exitErr.ExitCode()
			return
		}
		p.exitCode = exitErr.ExitCode()
	})
	return p.exitCode, p.signalName, p.waitErr
}

func (p *execWorkerProcess) drainStderrBounded() {
	if p.stderrDone == nil {
		return
	}
	timer := time.NewTimer(stderrDrainGraceAfterExit)
	defer timer.Stop()
	select {
	case <-p.stderrDone:
		return
	case <-timer.C:
	}
	if p.stderrPipe != nil {
		if dl, ok := p.stderrPipe.(interface{ SetReadDeadline(time.Time) error }); ok {
			_ = dl.SetReadDeadline(time.Now())
		}
		_ = p.stderrPipe.Close()
	}
	select {
	case <-p.stderrDone:
	case <-time.After(250 * time.Millisecond):
	}
}

func (p *execWorkerProcess) Terminate(ctx context.Context, grace time.Duration) error {
	if p.pid <= 0 {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	return p.terminateTree(ctx, p.pid, grace)
}

// UnexpectedExitMessage describes a worker that exited without writing a final result event.
func UnexpectedExitMessage(exitCode int, signalName string) (interrupted bool, message string) {
	if signalName != "" {
		switch signalName {
		case "terminated", "SIGTERM", "interrupt", "SIGINT", "hangup", "SIGHUP":
			return true, fmt.Sprintf("Stopped by %s before writing a result, for example because WGS Extract or the computer shut down. Run it again.", signalName)
		case "killed", "SIGKILL":
			return false, "The worker was killed (SIGKILL) before writing a result, possibly because the computer ran out of memory; its log has details."
		default:
			return false, fmt.Sprintf("The worker stopped on %s without a result; its log has details.", signalName)
		}
	}
	if exitCode == -9 {
		return false, "The worker was killed (SIGKILL) before writing a result, possibly because the computer ran out of memory; its log has details."
	}
	if exitCode == -15 || exitCode == -2 || exitCode == -1 {
		return true, fmt.Sprintf("Stopped by signal %d before writing a result, for example because WGS Extract or the computer shut down. Run it again.", -exitCode)
	}
	return false, fmt.Sprintf("The worker exited (%d) without a result; its log has details.", exitCode)
}
