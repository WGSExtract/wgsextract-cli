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
	warmPreflightIdleTTL          = 10 * time.Minute
	warmPreflightMaxRequests      = 200
	warmPreflightHandshakeTimeout = 15 * time.Second
	warmPreflightShutdownWait     = 3 * time.Second
	warmPreflightMinReapDelay     = 10 * time.Millisecond
)

var (
	errServeUnsupported      = errors.New("plan_helper --serve protocol unsupported")
	errWarmWorkerExitedEarly = errors.New("warm preflight worker exited during handshake")
	errWarmFallbackOneShot   = errors.New("warm preflight worker unavailable; fall back to one-shot")
)

func preflightContextRequestError(err error) *RequestError {
	if errors.Is(err, context.DeadlineExceeded) {
		return &RequestError{Status: http.StatusGatewayTimeout, Code: "preflight_timeout", Message: "Operation preflight timed out."}
	}
	return &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight was cancelled."}
}

type serveReadyBanner struct {
	Ready    bool `json:"ready"`
	Protocol int  `json:"protocol"`
}

type warmPreflightWorker struct {
	key    string
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	stdout *bufio.Reader
	// exited closes as soon as the child's stderr pipe hits EOF (indicating
	// process exit) WITHOUT calling cmd.Wait(), keeping the OS PID pinned
	// (unrecyclable) until terminate() finishes signalling and reaps via cmd.Wait().
	exited   chan struct{}
	done     chan struct{}
	uses     int
	lastUsed time.Time

	termMu     sync.Mutex
	terminated bool
}

func (w *warmPreflightWorker) alive() bool {
	w.termMu.Lock()
	terminated := w.terminated
	w.termMu.Unlock()
	if terminated {
		return false
	}
	select {
	case <-w.exited:
		return false
	case <-w.done:
		return false
	default:
		return true
	}
}

func (w *warmPreflightWorker) terminate() {
	w.termMu.Lock()
	if w.terminated {
		w.termMu.Unlock()
		select {
		case <-w.done:
		case <-time.After(warmPreflightShutdownWait):
		}
		return
	}
	w.terminated = true
	proc := w.cmd.Process
	w.termMu.Unlock()

	_ = w.stdin.Close()

	// cmd.Wait() has not been called yet, so the child's PID cannot be recycled
	// by the OS while we signal its process tree. Always signal the tree (even
	// if stderr closed early) so descendant processes cannot survive shutdown.
	if proc != nil {
		termCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		if err := runner.TerminateProcessTree(termCtx, proc.Pid, 250*time.Millisecond); err != nil {
			_ = proc.Kill()
		}
		cancel()
	}

	// Reap the child process exactly once after signalling completes.
	go func() {
		_ = w.cmd.Wait()
		close(w.done)
	}()

	select {
	case <-w.done:
	case <-time.After(warmPreflightShutdownWait):
		if proc != nil {
			_ = proc.Kill()
		}
		select {
		case <-w.done:
		case <-time.After(500 * time.Millisecond):
		}
	}
}

type preflightWorkerPool struct {
	mu                   sync.Mutex
	idle                 []*warmPreflightWorker
	active               map[*warmPreflightWorker]struct{}
	unsupported          map[string]bool
	prewarming           map[string]bool
	prewarmCancels       map[*context.CancelFunc]struct{}
	prewarmWG            sync.WaitGroup
	idleTTL              time.Duration
	reaper               *time.Timer
	reaperGeneration     uint64
	closed               bool
	testBeforeReap       func()
	testAfterReap        func()
	testOnReleaseDiscard func() // optional test seam invoked while releaseDiscard runs
}

func (p *preflightWorkerPool) ttlLocked() time.Duration {
	if p.idleTTL > 0 {
		return p.idleTTL
	}
	return warmPreflightIdleTTL
}

func (p *preflightWorkerPool) setIdleTTL(ttl time.Duration) {
	if ttl <= 0 {
		return
	}
	p.mu.Lock()
	p.idleTTL = ttl
	p.mu.Unlock()
}

// canonicalEnvEntries normalizes environment slices into deterministic sorted order
// with last-value-wins duplicate handling, preserving Windows per-drive entries
// such as "=C:=C:\work" and case-folded keys on Windows.
func canonicalEnvEntries(env []string) []string {
	if len(env) == 0 {
		return nil
	}
	byKey := make(map[string]string, len(env))
	for _, entry := range env {
		sep := strings.IndexByte(entry, '=')
		if sep == 0 {
			// Windows drive-current-directory entries start with '=' (e.g. "=C:=C:\dir").
			if next := strings.IndexByte(entry[1:], '='); next >= 0 {
				sep = next + 1
			} else {
				sep = -1
			}
		}
		if sep <= 0 {
			byKey[entry] = entry
			continue
		}
		normKey := entry[:sep]
		if runtime.GOOS == "windows" {
			normKey = strings.ToUpper(normKey)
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

func warmWorkerKeyWithIdentity(executable string, args []string, cwd string, env []string, exeIdentity string) string {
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
	h.Write([]byte{0})
	h.Write([]byte(exeIdentity))
	return hex.EncodeToString(h.Sum(nil))
}

func warmWorkerKey(executable string, args []string, cwd string, env []string) string {
	return warmWorkerKeyWithIdentity(executable, args, cwd, env, executableFingerprint(executable))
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
	ttl := p.ttlLocked()
	var chosen *warmPreflightWorker
	var keep []*warmPreflightWorker
	var discard []*warmPreflightWorker
	for _, w := range p.idle {
		expired := now.Sub(w.lastUsed) >= ttl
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
		p.reaperGeneration++
	}
	p.mu.Unlock()

	for _, w := range discard {
		go w.terminate()
	}
	return chosen, false
}

func (p *preflightWorkerPool) tryBeginPrewarm(key string) bool {
	now := time.Now()
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed || p.unsupported[key] || p.prewarming[key] {
		return false
	}
	ttl := p.ttlLocked()
	for _, w := range p.idle {
		if w.key == key && w.alive() && now.Sub(w.lastUsed) < ttl {
			return false
		}
	}
	for w := range p.active {
		if w.key == key && w.alive() {
			return false
		}
	}
	if p.prewarming == nil {
		p.prewarming = make(map[string]bool)
	}
	p.prewarming[key] = true
	return true
}

func (p *preflightWorkerPool) endPrewarm(key string) {
	p.mu.Lock()
	delete(p.prewarming, key)
	p.mu.Unlock()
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
	hook := p.testOnReleaseDiscard
	p.mu.Unlock()
	w.terminate()
	if hook != nil {
		hook()
	}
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
		p.scheduleReaperLocked(p.ttlLocked())
	}
	p.mu.Unlock()

	for _, old := range evict {
		go old.terminate()
	}
}

func (p *preflightWorkerPool) scheduleReaperLocked(delay time.Duration) {
	if p.reaper != nil {
		p.reaper.Stop()
	}
	p.reaperGeneration++
	generation := p.reaperGeneration
	p.reaper = time.AfterFunc(delay, func() { p.reapExpiredGeneration(generation) })
}

func (p *preflightWorkerPool) reapExpired() {
	p.mu.Lock()
	generation := p.reaperGeneration
	p.mu.Unlock()
	p.reapExpiredGeneration(generation)
}

func (p *preflightWorkerPool) reapExpiredGeneration(generation uint64) {
	if p.testBeforeReap != nil {
		p.testBeforeReap()
	}
	if p.testAfterReap != nil {
		defer p.testAfterReap()
	}
	now := time.Now()
	var discard []*warmPreflightWorker
	p.mu.Lock()
	if generation != p.reaperGeneration || p.closed {
		p.mu.Unlock()
		return
	}
	ttl := p.ttlLocked()
	var keep []*warmPreflightWorker
	var nextDelay time.Duration
	for _, w := range p.idle {
		age := now.Sub(w.lastUsed)
		if !w.alive() || age >= ttl {
			discard = append(discard, w)
		} else {
			keep = append(keep, w)
			rem := ttl - age
			if nextDelay == 0 || rem < nextDelay {
				nextDelay = rem
			}
		}
	}
	p.idle = keep
	if len(p.idle) > 0 && !p.closed {
		if nextDelay < warmPreflightMinReapDelay {
			nextDelay = warmPreflightMinReapDelay
		}
		p.scheduleReaperLocked(nextDelay)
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
		p.reaperGeneration++
	}
	cancels := make([]context.CancelFunc, 0, len(p.prewarmCancels))
	for cancelPtr := range p.prewarmCancels {
		cancels = append(cancels, *cancelPtr)
	}
	p.prewarmCancels = nil
	workers := append([]*warmPreflightWorker(nil), p.idle...)
	for w := range p.active {
		workers = append(workers, w)
	}
	p.idle = nil
	p.active = nil
	p.mu.Unlock()

	for _, cancel := range cancels {
		cancel()
	}
	for _, w := range workers {
		w.terminate()
	}
	p.prewarmWG.Wait()
}

// Prewarm starts one warm persistent Python preflight worker synchronously if none
// is currently alive or being prewarmed for the active runtime. Best-effort: returns
// immediately if the pool is closed, unsupported, or custom Args bypass the warm pool.
func (e *PythonPreflightEvaluator) Prewarm(ctx context.Context) error {
	if e == nil || e.pool.isClosed() || len(e.Args) > 0 {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if e.IdleTTL > 0 {
		e.pool.setIdleTTL(e.IdleTTL)
	}
	rt, err := e.resolvePreflightRuntime(ctx, nil)
	if err != nil {
		return err
	}
	serveArgs := append(append([]string(nil), rt.args...), "--serve")
	key := warmWorkerKeyWithIdentity(rt.executable, serveArgs, rt.cwd, rt.bridgeEnv, rt.exeIdentity)
	if !e.pool.tryBeginPrewarm(key) {
		return nil
	}
	defer e.pool.endPrewarm(key)

	w, serr := e.spawnWarmPreflightWorker(ctx, rt.executable, serveArgs, rt.cwd, rt.bridgeEnv, key)
	if serr != nil {
		if errors.Is(serr, errServeUnsupported) {
			e.pool.markUnsupported(key)
		}
		return serr
	}
	e.pool.checkin(w)
	return nil
}

// StartPrewarm launches a non-blocking background prewarm tracked by the pool so
// daemon startup is never delayed and Close() cleanly cancels and reaps the worker.
func (e *PythonPreflightEvaluator) StartPrewarm(parentCtx context.Context) {
	if e == nil || len(e.Args) > 0 {
		return
	}
	if parentCtx == nil {
		parentCtx = context.Background()
	}
	pctx, cancel := context.WithCancel(parentCtx)
	cancelPtr := &cancel

	e.pool.mu.Lock()
	if e.pool.closed {
		e.pool.mu.Unlock()
		cancel()
		return
	}
	if e.pool.prewarmCancels == nil {
		e.pool.prewarmCancels = make(map[*context.CancelFunc]struct{})
	}
	e.pool.prewarmCancels[cancelPtr] = struct{}{}
	e.pool.prewarmWG.Add(1)
	e.pool.mu.Unlock()

	go func() {
		defer func() {
			cancel()
			e.pool.mu.Lock()
			delete(e.pool.prewarmCancels, cancelPtr)
			e.pool.mu.Unlock()
			e.pool.prewarmWG.Done()
		}()
		_ = e.Prewarm(pctx)
	}()
}

// Close shuts down any idle or active persistent Python preflight workers.
func (e *PythonPreflightEvaluator) Close() {
	if e == nil {
		return
	}
	e.InvalidateStaticCaches()
	e.pool.closeAll()
}

func (e *PythonPreflightEvaluator) spawnWarmPreflightWorker(
	ctx context.Context,
	executable string,
	args []string,
	cwd string,
	env []string,
	key string,
) (*warmPreflightWorker, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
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
	if err := ctx.Err(); err != nil {
		_ = stdinPipe.Close()
		_ = stdoutPipe.Close()
		_ = stderrPipe.Close()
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
		exited:   make(chan struct{}),
		done:     make(chan struct{}),
		lastUsed: time.Now(),
	}
	go func() {
		e.drainPreflightStderr(stderrPipe, fmt.Sprintf("warm worker %d", cmd.Process.Pid))
		close(w.exited)
	}()

	// Register the worker as active BEFORE handshake negotiation so Close()
	// tracks and terminates in-flight handshakes too.
	if !e.pool.registerActive(w) {
		return nil, context.Canceled
	}

	// Negotiate the --serve handshake before dispatching any real request so an
	// older CLI that ignores --serve and blocks on stdin EOF triggers one-shot
	// fallback instead of stalling ordinary preflights.
	hsCtx, hsCancel := context.WithTimeout(ctx, warmPreflightHandshakeTimeout)
	watchStop := make(chan struct{})
	watchExited := make(chan struct{})
	handshakeAborted := false
	go func() {
		defer close(watchExited)
		select {
		case <-hsCtx.Done():
			handshakeAborted = true
			w.terminate()
		case <-watchStop:
		}
	}()
	bannerLine, oversized, readErr := readBoundedLine(w.stdout, 4096)
	if e.testAfterHandshakeRead != nil {
		e.testAfterHandshakeRead(func() {
			hsCancel()
			<-watchExited
		})
	}
	close(watchStop)
	<-watchExited
	hsCancel()

	validBanner := false
	if !oversized && readErr == nil && len(bannerLine) > 0 {
		var banner serveReadyBanner
		if err := json.Unmarshal(bannerLine, &banner); err == nil && banner.Ready && banner.Protocol == 1 {
			validBanner = true
		}
	}

	if handshakeAborted || !w.alive() || e.pool.isClosed() {
		e.pool.releaseDiscard(w)
		if e.pool.isClosed() {
			return nil, context.Canceled
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if validBanner {
			return nil, errWarmWorkerExitedEarly
		}
		return nil, errServeUnsupported
	}
	if !validBanner {
		e.pool.releaseDiscard(w)
		if e.pool.isClosed() {
			return nil, context.Canceled
		}
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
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
	return e.invokeWarmWithIdentity(
		runCtx,
		resolvedExecutable,
		resolvedArgs,
		cwd,
		env,
		executableFingerprint(resolvedExecutable),
		action,
		payload,
		maxStdout,
	)
}

func (e *PythonPreflightEvaluator) invokeWarmWithIdentity(
	runCtx context.Context,
	resolvedExecutable string,
	resolvedArgs []string,
	cwd string,
	env []string,
	exeIdentity string,
	action string,
	payload []byte,
	maxStdout int,
) (json.RawMessage, error) {
	if e.pool.isClosed() {
		return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
	}
	if err := runCtx.Err(); err != nil {
		return nil, preflightContextRequestError(err)
	}
	serveArgs := append(append([]string(nil), resolvedArgs...), "--serve")
	key := warmWorkerKeyWithIdentity(resolvedExecutable, serveArgs, cwd, env, exeIdentity)
	if e.pool.isUnsupported(key) {
		return nil, errServeUnsupported
	}

	canRetryRead := isIdempotentPreflightAction(action)
	for attempt := 0; attempt < 2; attempt++ {
		if e.pool.isClosed() {
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
		}
		if err := runCtx.Err(); err != nil {
			return nil, preflightContextRequestError(err)
		}
		var (
			w      *warmPreflightWorker
			closed bool
		)
		// Only reuse an idle worker on the initial attempt; a bounded retry
		// always spawns a fresh worker so a second stale idle worker cannot
		// defeat recovery.
		if attempt == 0 {
			w, closed = e.pool.checkout(key)
			if closed {
				return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
			}
		}
		if w == nil {
			if e.pool.isClosed() {
				return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
			}
			if err := runCtx.Err(); err != nil {
				return nil, preflightContextRequestError(err)
			}
			var serr error
			w, serr = e.spawnWarmPreflightWorker(runCtx, resolvedExecutable, serveArgs, cwd, env, key)
			if serr != nil {
				if e.pool.isClosed() {
					return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
				}
				if err := runCtx.Err(); err != nil {
					return nil, preflightContextRequestError(err)
				}
				if errors.Is(serr, errWarmWorkerExitedEarly) {
					if attempt == 0 {
						continue
					}
					return nil, errWarmFallbackOneShot
				}
				if errors.Is(serr, errServeUnsupported) {
					e.pool.markUnsupported(key)
					return nil, errServeUnsupported
				}
				return nil, &RequestError{
					Status:  http.StatusServiceUnavailable,
					Code:    "preflight_unavailable",
					Message: fmt.Sprintf("Could not start Python preflight: %v", serr),
				}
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

		nWritten, writeErr := w.stdin.Write(payload)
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
		if err := runCtx.Err(); err != nil {
			e.pool.releaseDiscard(w)
			return nil, preflightContextRequestError(err)
		}
		if e.pool.isClosed() {
			e.pool.releaseDiscard(w)
			return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
		}
		if writeErr != nil || readErr != nil || len(line) == 0 {
			e.pool.releaseDiscard(w)
			if e.pool.isClosed() {
				return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_cancelled", Message: "Operation preflight pool is closed."}
			}
			if err := runCtx.Err(); err != nil {
				return nil, preflightContextRequestError(err)
			}
			// Only retry when zero bytes were written (not delivered) or the
			// action is explicitly allowlisted as idempotent/read-only.
			if attempt == 0 && ((writeErr != nil && nWritten == 0) || canRetryRead) {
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
			return nil, &RequestError{Status: status, Code: code, Message: msg, OnlineOnly: envResp.Error.OnlineOnly, AdmittedFolder: envResp.Error.AdmittedFolder}
		}
		return envResp.Data, nil
	}
	return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "preflight_unavailable", Message: "Python preflight unavailable."}
}
