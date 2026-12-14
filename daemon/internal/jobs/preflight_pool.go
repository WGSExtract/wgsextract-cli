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
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	warmPreflightMaxIdle          = 2
	warmPreflightIdleTTL          = 60 * time.Second
	warmPreflightMaxRequests      = 200
	warmPreflightHandshakeTimeout = 5 * time.Second
	warmPreflightShutdownWait     = 3 * time.Second
)

var errServeUnsupported = errors.New("plan_helper --serve protocol unsupported")

type serveReadyBanner struct {
	Ready    bool `json:"ready"`
	Protocol int  `json:"protocol"`
}

func isIdempotentPreflightAction(action string) bool {
	switch action {
	case "list_ops",
		"openapi",
		"describe_op",
		"estimate",
		"prepare",
		"list_lookups",
		"lookup",
		"capabilities",
		"list_working_copies",
		"job_coverage",
		"prepare_analysis_batch",
		"describe_rerun",
		"prepare_rerun",
		"prepare_alternate_output",
		"prepare_public_download",
		"library_scan",
		"library_scan_validate":
		return true
	default:
		return false
	}
}

type warmPreflightWorker struct {
	key      string
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	stdout   *bufio.Reader
	done     chan struct{}
	uses     int
	lastUsed time.Time

	closeMu sync.Mutex
	closed  bool
	reaped  bool
}

func (w *warmPreflightWorker) terminate() {
	w.closeMu.Lock()
	if w.closed {
		w.closeMu.Unlock()
		select {
		case <-w.done:
		case <-time.After(warmPreflightShutdownWait):
		}
		return
	}
	w.closed = true
	alreadyReaped := w.reaped
	proc := w.cmd.Process
	w.closeMu.Unlock()

	_ = w.stdin.Close()
	if !alreadyReaped && proc != nil {
		termCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		if err := runner.TerminateProcessTree(termCtx, proc.Pid, 250*time.Millisecond); err != nil {
			_ = proc.Kill()
		}
		cancel()
	}
	select {
	case <-w.done:
	case <-time.After(warmPreflightShutdownWait):
		if proc != nil {
			w.closeMu.Lock()
			stillAlive := !w.reaped
			w.closeMu.Unlock()
			if stillAlive {
				_ = proc.Kill()
			}
		}
	}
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
	mu          sync.Mutex
	idle        []*warmPreflightWorker
	active      map[*warmPreflightWorker]struct{}
	unsupported map[string]bool
	reaper      *time.Timer
	closed      bool
}

// canonicalEnvEntries normalizes environment slices into deterministic sorted order
// with last-value-wins duplicate handling and case-folded keys on Windows so Go map
// iteration order in Pixi activation never causes spurious pool evictions.
func canonicalEnvEntries(env []string) []string {
	if len(env) == 0 {
		return nil
	}
	byKey := make(map[string]string, len(env))
	for _, entry := range env {
		k, _, ok := strings.Cut(entry, "=")
		if !ok {
			byKey[entry] = entry
			continue
		}
		normKey := k
		if runtime.GOOS == "windows" {
			normKey = strings.ToUpper(k)
		}
		byKey[normKey] = entry
	}
	keys := make([]string, 0, len(byKey))
	for k := range byKey {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, byKey[k])
	}
	return out
}

func warmWorkerKey(executable string, args []string, cwd string, env []string) string {
	h := sha256.New()
	h.Write([]byte(executable))
	h.Write([]byte{0})
	for _, a := range args {
		h.Write([]byte(a))
		h.Write([]byte{1})
	}
	h.Write([]byte{0})
	h.Write([]byte(cwd))
	h.Write([]byte{0})
	for _, entry := range canonicalEnvEntries(env) {
		h.Write([]byte(entry))
		h.Write([]byte{0})
	}
	return hex.EncodeToString(h.Sum(nil))
}

func (p *preflightWorkerPool) isUnsupported(key string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.unsupported[key]
}

func (p *preflightWorkerPool) markUnsupported(key string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.unsupported == nil {
		p.unsupported = make(map[string]bool)
	}
	p.unsupported[key] = true
}

func (p *preflightWorkerPool) isClosed() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.closed
}

func (p *preflightWorkerPool) checkout(key string) (*warmPreflightWorker, bool) {
	now := time.Now()
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		return nil, true
	}
	if len(p.idle) == 0 {
		p.mu.Unlock()
		return nil, false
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
	if chosen != nil {
		if p.active == nil {
			p.active = make(map[*warmPreflightWorker]struct{})
		}
		p.active[chosen] = struct{}{}
	}
	if len(p.idle) == 0 && p.reaper != nil {
		p.reaper.Stop()
		p.reaper = nil
	}
	p.mu.Unlock()

	for _, w := range discard {
		go w.terminate()
	}
	return chosen, false
}

func (p *preflightWorkerPool) registerActive(w *warmPreflightWorker) bool {
	p.mu.Lock()
	if p.closed {
		p.mu.Unlock()
		w.terminate()
		return false
	}
	if p.active == nil {
		p.active = make(map[*warmPreflightWorker]struct{})
	}
	p.active[w] = struct{}{}
	p.mu.Unlock()
	return true
}

func (p *preflightWorkerPool) releaseDiscard(w *warmPreflightWorker) {
	p.mu.Lock()
	delete(p.active, w)
	p.mu.Unlock()
	w.terminate()
}

func (p *preflightWorkerPool) checkin(w *warmPreflightWorker) {
	if !w.alive() || w.uses >= warmPreflightMaxRequests {
		p.releaseDiscard(w)
		return
	}
	w.lastUsed = time.Now()
	var evict []*warmPreflightWorker
	p.mu.Lock()
	delete(p.active, w)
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
	workers := append([]*warmPreflightWorker(nil), p.idle...)
	for w := range p.active {
		workers = append(workers, w)
	}
	p.idle = nil
	p.active = nil
	p.mu.Unlock()

	for _, w := range workers {
		w.terminate()
	}
}

// Close shuts down any idle or active persistent Python preflight workers.
func (e *PythonPreflightEvaluator) Close() {
	if e == nil {
		return
	}
	e.pool.closeAll()
}

func spawnWarmPreflightWorker(
	ctx context.Context,
	executable string,
	args []string,
	cwd string,
	env []string,
	key string,
) (*warmPreflightWorker, error) {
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

	w := &warmPreflightWorker{
		key:      key,
		cmd:      cmd,
		stdin:    stdinPipe,
		stdout:   bufio.NewReaderSize(stdoutPipe, 64*1024),
		done:     make(chan struct{}),
		lastUsed: time.Now(),
	}
	go func() {
		_, _ = io.Copy(io.Discard, stderrPipe)
	}()
	go func() {
		_ = cmd.Wait()
		w.closeMu.Lock()
		w.reaped = true
		w.closeMu.Unlock()
		close(w.done)
	}()

	// Negotiate the --serve handshake before dispatching any real request so an
	// older CLI that ignores --serve and blocks on stdin EOF triggers one-shot
	// fallback instead of stalling ordinary preflights.
	hsCtx, hsCancel := context.WithTimeout(ctx, warmPreflightHandshakeTimeout)
	watchStop := make(chan struct{})
	watchExited := make(chan struct{})
	go func() {
		defer close(watchExited)
		select {
		case <-hsCtx.Done():
			w.terminate()
		case <-watchStop:
		}
	}()
	bannerLine, oversized, readErr := readBoundedLine(w.stdout, 4096)
	close(watchStop)
	<-watchExited
	hsCancel()

	if oversized || readErr != nil || len(bannerLine) == 0 {
		w.terminate()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errServeUnsupported
	}
	var banner serveReadyBanner
	if err := json.Unmarshal(bannerLine, &banner); err != nil || !banner.Ready || banner.Protocol != 1 {
		w.terminate()
		return nil, errServeUnsupported
	}
	return w, nil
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
	resolvedArgs []string,
	cwd string,
	env []string,
	action string,
	payload []byte,
	maxStdout int,
) (json.RawMessage, error) {
	serveArgs := append(append([]string(nil), resolvedArgs...), "--serve")
	key := warmWorkerKey(resolvedExecutable, serveArgs, cwd, env)
	if e.pool.isUnsupported(key) {
		return nil, errServeUnsupported
	}

	canRetryRead := isIdempotentPreflightAction(action)
	for attempt := 0; attempt < 2; attempt++ {
		w, closed := e.pool.checkout(key)
		if closed {
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
		}
		reused := w != nil
		if w == nil {
			if e.pool.isClosed() {
				return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
			}
			var serr error
			w, serr = spawnWarmPreflightWorker(runCtx, resolvedExecutable, serveArgs, cwd, env, key)
			if serr != nil {
				if errors.Is(serr, errServeUnsupported) {
					e.pool.markUnsupported(key)
					return nil, errServeUnsupported
				}
				if runCtx.Err() != nil {
					if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
						return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
					}
					return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight was cancelled."}
				}
				return nil, &RequestError{
					Status:  http.StatusServiceUnavailable,
					Code:    "preflight_unavailable",
					Message: fmt.Sprintf("Could not start Python preflight: %v", serr),
				}
			}
			if !e.pool.registerActive(w) {
				return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
			}
		}

		watchDone := make(chan struct{})
		watchExited := make(chan struct{})
		go func(worker *warmPreflightWorker) {
			defer close(watchExited)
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
		<-watchExited

		if oversized {
			e.pool.releaseDiscard(w)
			return nil, &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Preflight response exceeded size limit."}
		}
		if runCtx.Err() != nil {
			e.pool.releaseDiscard(w)
			if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
				return nil, &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
			}
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight was cancelled."}
		}
		if writeErr != nil || readErr != nil || len(line) == 0 {
			e.pool.releaseDiscard(w)
			// Only retry a failed write (request not delivered) or a lost response on
			// an explicitly idempotent read-only action. Never replay mutating actions
			// after the request was written.
			if reused && attempt == 0 && (writeErr != nil || canRetryRead) {
				continue
			}
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_unavailable", Message: "Python preflight exited without a response."}
		}

		var envResp preflightBridgeResponse
		if err := json.Unmarshal(line, &envResp); err != nil {
			e.pool.releaseDiscard(w)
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
