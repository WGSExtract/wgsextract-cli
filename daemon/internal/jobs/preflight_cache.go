package jobs

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

type staticPreflightCall[T any] struct {
	done chan struct{}
	val  T
	err  error
}

// staticPreflightCache memoizes a static Python preflight response keyed by
// resolved runtime identity, coalescing concurrent cold callers and never
// caching transient errors.
type staticPreflightCache[T any] struct {
	mu         sync.Mutex
	generation uint64
	key        string
	hasValue   bool
	value      T
	inflight   map[string]*staticPreflightCall[T]
}

func (c *staticPreflightCache[T]) clear() {
	c.mu.Lock()
	c.generation++
	c.key = ""
	c.hasValue = false
	var zero T
	c.value = zero
	c.mu.Unlock()
}

func (c *staticPreflightCache[T]) getOrFetch(
	ctx context.Context,
	key string,
	fetch func(context.Context) (T, error),
	clone func(T) T,
) (T, error) {
	var zero T
	if ctx != nil && ctx.Err() != nil {
		return zero, ctx.Err()
	}

	c.mu.Lock()
	if c.hasValue && c.key == key {
		v := c.value
		c.mu.Unlock()
		return clone(v), nil
	}
	if call, ok := c.inflight[key]; ok {
		c.mu.Unlock()
		return waitStaticCall(ctx, call, clone)
	}
	if c.inflight == nil {
		c.inflight = make(map[string]*staticPreflightCall[T])
	}
	startGen := c.generation
	call := &staticPreflightCall[T]{done: make(chan struct{})}
	c.inflight[key] = call
	c.mu.Unlock()

	fetchCtx := context.Background()
	if ctx != nil {
		fetchCtx = context.WithoutCancel(ctx)
	}
	go func() {
		val, err := fetch(fetchCtx)
		c.mu.Lock()
		if cur, ok := c.inflight[key]; ok && cur == call {
			delete(c.inflight, key)
		}
		if err == nil && c.generation == startGen {
			c.key = key
			c.value = val
			c.hasValue = true
		}
		call.val = val
		call.err = err
		close(call.done)
		c.mu.Unlock()
	}()

	return waitStaticCall(ctx, call, clone)
}

func waitStaticCall[T any](ctx context.Context, call *staticPreflightCall[T], clone func(T) T) (T, error) {
	var zero T
	if ctx == nil {
		<-call.done
	} else {
		select {
		case <-call.done:
		case <-ctx.Done():
			return zero, ctx.Err()
		}
	}
	if call.err != nil {
		return zero, call.err
	}
	return clone(call.val), nil
}

func cloneOperationSpecs(in []OperationSpec) []OperationSpec {
	if in == nil {
		return []OperationSpec{}
	}
	out := make([]OperationSpec, len(in))
	for i, spec := range in {
		cp := spec
		cp.InputSchema = cloneMap(spec.InputSchema)
		cp.ReadOnlySchema = cloneMap(spec.ReadOnlySchema)
		out[i] = cp
	}
	return out
}

func (e *PythonPreflightEvaluator) staticCacheKey() (string, error) {
	executable := e.Executable
	effectiveEnv := e.Env
	if executable == "" && e.ResolvePython != nil {
		if resolvedExe, resolvedEnv := e.ResolvePython(); resolvedExe != "" {
			executable = resolvedExe
			if effectiveEnv == nil && resolvedEnv != nil {
				effectiveEnv = resolvedEnv
			}
		}
	}
	args := append([]string(nil), e.Args...)
	if executable == "" {
		executable = "python3"
		if len(args) == 0 {
			args = []string{"-m", PlanHelperModule}
		}
	} else if len(args) == 0 {
		args = []string{"-m", PlanHelperModule}
	}
	resolved, err := runner.PlatformCommand(executable, args)
	if err != nil {
		return "", &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: "Python preflight runtime is unavailable.",
		}
	}
	bridgeEnv := pythonBridgeEnvWithDir(effectiveEnv, resolved.Executable, e.Cwd)
	key := warmWorkerKey(resolved.Executable, resolved.Args, e.Cwd, bridgeEnv)

	exePath := resolved.Executable
	if lookedUp, lerr := exec.LookPath(exePath); lerr == nil {
		exePath = lookedUp
	}
	if realPath, rerr := filepath.EvalSymlinks(exePath); rerr == nil {
		exePath = realPath
	}
	if info, serr := os.Stat(exePath); serr == nil {
		key = fmt.Sprintf("%s|%s|%d|%d", key, exePath, info.Size(), info.ModTime().UnixNano())
	}
	return key, nil
}

// InvalidateStaticCaches drops memoized static Python responses (operation
// catalogue, host capabilities, OpenAPI document) so the next call refetches.
func (e *PythonPreflightEvaluator) InvalidateStaticCaches() {
	if e == nil {
		return
	}
	e.opsCache.clear()
	e.capsCache.clear()
	e.openapiCache.clear()
}
