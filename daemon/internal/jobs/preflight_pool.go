package jobs

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os/exec"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	warmPreflightMaxIdle     = 2
	warmPreflightIdleTTL     = 60 * time.Second
	warmPreflightMaxRequests = 200
)

type warmPreflightWorker struct {
	key      string
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	stdout   *bufio.Reader
	done     chan struct{}
	uses     int
	lastUsed time.Time
	closeMu  sync.Mutex
	closed   bool
}

func (w *warmPreflightWorker) terminate() {
	w.closeMu.Lock()
	if w.closed {
		w.closeMu.Unlock()
		return
	}
	w.closed = true
	w.closeMu.Unlock()

	_ = w.stdin.Close()
	if w.cmd.Process != nil {
		termCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		_ = runner.TerminateProcessTree(termCtx, w.cmd.Process.Pid, 250*time.Millisecond)
		cancel()
	}
	<-w.done
}

func (w *warmPreflightWorker) alive() bool {
	select {
	case <-w.done:
		return false
	default:
		return true
	}
}

type preflightWorkerPool struct {
	mu     sync.Mutex
	idle   []*warmPreflightWorker
	reaper *time.Timer
	closed bool
}

func warmWorkerKey(executable, cwd string, env []string) string {
	h := sha256.New()
	h.Write([]byte(executable))
	h.Write([]byte{0})
	h.Write([]byte(cwd))
	h.Write([]byte{0})
	for _, entry := range env {
		h.Write([]byte(entry))
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (p *preflightWorkerPool) checkout(key string) *warmPreflightWorker {
	now := time.Now()
	p.mu.Lock()
	if p.closed || len(p.idle) == 0 {
		p.mu.Unlock()
		return nil
	}
	var chosen *warmPreflightWorker
	var keep []*warmPreflightWorker
	var discard []*warmPreflightWorker
	for _, w := range p.idle {
		expired := now.Sub(w.lastUsed) >= warmPreflightIdleTTL
		if !w.alive() || expired || w.key != key {
			discard = append(discard, w)
			continue
		}
		if chosen == nil {
			chosen = w
			continue
		}
		keep = append(keep, w)
	}
	p.idle = keep
	if len(p.idle) == 0 && p.reaper != nil {
		p.reaper.Stop()
		p.reaper = nil
	}
	p.mu.Unlock()

	for _, w := range discard {
		go w.terminate()
	}
	return chosen
}

func (p *preflightWorkerPool) checkin(w *warmPreflightWorker) {
	if !w.alive() || w.uses >= warmPreflightMaxRequests {
		go w.terminate()
		return
	}
	w.lastUsed = time.Now()
	var evict []*warmPreflightWorker
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		go w.terminate()
		return
	}
	p.idle = append(p.idle, w)
	for len(p.idle) > warmPreflightMaxIdle {
		evict = append(evict, p.idle[0])
		p.idle = p.idle[1:]
	}
	if p.reaper == nil {
		p.reaper = time.AfterFunc(warmPreflightIdleTTL, p.reapExpired)
	}
	p.mu.Unlock()

	for _, old := range evict {
		go old.terminate()
	}
}

func (p *preflightWorkerPool) reapExpired() {
	now := time.Now()
	var discard []*warmPreflightWorker
	p.mu.Lock()
	var keep []*warmPreflightWorker
	for _, w := range p.idle {
		if !w.alive() || now.Sub(w.lastUsed) >= warmPreflightIdleTTL {
			discard = append(discard, w)
		} else {
			keep = append(keep, w)
		}
	}
	p.idle = keep
	if len(p.idle) > 0 && !p.closed {
		p.reaper = time.AfterFunc(warmPreflightIdleTTL, p.reapExpired)
	} else {
		p.reaper = nil
	}
	p.mu.Unlock()

	for _, w := range discard {
		go w.terminate()
	}
}

func (p *preflightWorkerPool) closeAll() {
	p.mu.Lock()
	p.closed = true
	if p.reaper != nil {
		p.reaper.Stop()
		p.reaper = nil
	}
	workers := p.idle
	p.idle = nil
	p.mu.Unlock()

	for _, w := range workers {
		w.terminate()
	}
}

// Close shuts down any idle persistent Python preflight workers.
func (e *PythonPreflightEvaluator) Close() {
	if e == nil {
		return
	}
	e.pool.closeAll()
}

func spawnWarmPreflightWorker(executable string, args []string, cwd string, env []string, key string) (*warmPreflightWorker, error) {
	cmd := exec.Command(executable, args...)
	if cwd != "" {
		cmd.Dir = cwd
	}
	cmd.Env = env
	runner.ConfigureProcessGroup(cmd, false)

	stdinPipe, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		_ = stdinPipe.Close()
		return nil, err
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		_ = stdinPipe.Close()
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		_ = stdinPipe.Close()
		return nil, err
	}

	done := make(chan struct{})
	go func() {
		_, _ = io.Copy(io.Discard, stderrPipe)
	}()
	go func() {
		_ = cmd.Wait()
		close(done)
	}()

	return &warmPreflightWorker{
		key:      key,
		cmd:      cmd,
		stdin:    stdinPipe,
		stdout:   bufio.NewReaderSize(stdoutPipe, 64*1024),
		done:     done,
		lastUsed: time.Now(),
	}, nil
}

func readBoundedLine(r *bufio.Reader, maxBytes int) ([]byte, bool, error) {
	var buf bytes.Buffer
	for {
		chunk, err := r.ReadSlice('\n')
		if len(chunk) > 0 {
			if buf.Len()+len(chunk) > maxBytes {
				return nil, true, nil
			}
			buf.Write(chunk)
		}
		if err == nil {
			return bytes.TrimSpace(buf.Bytes()), false, nil
		}
		if errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		return bytes.TrimSpace(buf.Bytes()), false, err
	}
}

func (e *PythonPreflightEvaluator) invokeWarm(
	runCtx context.Context,
	resolvedExecutable string,
	cwd string,
	env []string,
	payload []byte,
	maxStdout int,
) (json.RawMessage, error) {
	serveArgs := []string{"-m", PlanHelperModule, "--serve"}
	key := warmWorkerKey(resolvedExecutable, cwd, env)

	for attempt := 0; attempt < 2; attempt++ {
		w := e.pool.checkout(key)
		reused := w != nil
		if w == nil {
			var serr error
			w, serr = spawnWarmPreflightWorker(resolvedExecutable, serveArgs, cwd, env, key)
			if serr != nil {
				return nil, &RequestError{
					Status:  http.StatusServiceUnavailable,
					Code:    "preflight_unavailable",
					Message: fmt.Sprintf("Could not start Python preflight: %v", serr),
				}
			}
		}

		watchDone := make(chan struct{})
		go func(worker *warmPreflightWorker) {
			select {
			case <-runCtx.Done():
				worker.terminate()
			case <-watchDone:
			}
		}(w)

		_, writeErr := w.stdin.Write(payload)
		var (
			line      []byte
			oversized bool
			readErr   error
		)
		if writeErr == nil {
			line, oversized, readErr = readBoundedLine(w.stdout, maxStdout)
		}
		close(watchDone)

		if oversized {
			w.terminate()
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Preflight response exceeded size limit."}
		}
		if runCtx.Err() != nil {
			w.terminate()
			if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
				return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
			}
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight was cancelled."}
		}
		if writeErr != nil || readErr != nil || len(line) == 0 {
			w.terminate()
			// Retry once with a fresh worker if a reused idle worker died before answering.
			if reused && attempt == 0 {
				continue
			}
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_unavailable", Message: "Python preflight exited without a response."}
		}

		var envResp preflightBridgeResponse
		if err := json.Unmarshal(line, &envResp); err != nil {
			w.terminate()
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Python preflight returned invalid JSON."}
		}

		w.uses++
		e.pool.checkin(w)

		if !envResp.OK {
			if envResp.Error == nil {
				return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Python preflight failed."}
			}
			status := envResp.Error.Status
			if status < 400 || status > 599 {
				status = http.StatusInternalServerError
			}
			code := strings.TrimSpace(envResp.Error.Code)
			if code == "" {
				code = "internal"
			}
			msg := strings.TrimSpace(envResp.Error.Message)
			if msg == "" {
				msg = "Preflight request failed."
			}
			return nil, &RequestError{Status: status, Code: code, Message: msg, OnlineOnly: envResp.Error.OnlineOnly}
		}
		return envResp.Data, nil
	}
	return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_unavailable", Message: "Python preflight unavailable."}
}
