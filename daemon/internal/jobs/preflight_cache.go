package jobs

import (
	"context"
	"fmt"
	"net/http"
	"os/exec"
	"path/filepath"
	"slices"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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

type resolvedPreflightRuntime struct {
	executable   string
	args         []string
	cwd          string
	effectiveEnv []string
	bridgeEnv    []string
	exeIdentity  string
	staticKey    string
	useWarmPool  bool
}

func executableFingerprint(executable string) string {
	exePath := executable
	if lookedUp, err := exec.LookPath(exePath); err == nil {
		exePath = lookedUp
	}
	if realPath, err := filepath.EvalSymlinks(exePath); err == nil {
		exePath = realPath
	}
	// Package installs normally replace the executable object. Include its full
	// identity and change time without reading executable data (or recalling it).
	// An in-place, same-object edit can still collide on coarse change times;
	// package/source changes without an executable change need explicit invalidation.
	if meta, err := confined.StatPath(exePath, true); err == nil {
		id := meta.ObjectID()
		return fmt.Sprintf("%s|%d|%d|%d|%d|%s|%d", exePath, meta.Size, meta.MtimeNs, id.Dev, id.Ino, id.Ino128, meta.CtimeNs)
	}
	return exePath
}

func (e *PythonPreflightEvaluator) resolvePreflightRuntime(ctx context.Context, extraArgs []string) (resolvedPreflightRuntime, error) {
	executable := e.Executable
	effectiveEnv := e.Env
	if executable == "" && e.ResolvePython != nil {
		resolvedExe, resolvedEnv, resolveErr := e.ResolvePython()
		if resolveErr != nil {
			return resolvedPreflightRuntime{}, resolveErr
		}
		if resolvedExe != "" {
			executable = resolvedExe
			if effectiveEnv == nil && resolvedEnv != nil {
				effectiveEnv = resolvedEnv
			}
		}
	}
	if effectiveEnv != nil {
		effectiveEnv = slices.Clone(effectiveEnv)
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
	if len(extraArgs) > 0 && len(e.Args) == 0 {
		args = append(args, extraArgs...)
	}
	resolved, err := runner.ResolvePlatformCommand(ctx, executable, args)
	if ctx != nil && ctx.Err() != nil {
		return resolvedPreflightRuntime{}, ctx.Err()
	}
	if err != nil {
		return resolvedPreflightRuntime{}, &RequestError{
			Status:  http.StatusServiceUnavailable,
			Code:    "preflight_unavailable",
			Message: "Python preflight runtime is unavailable.",
		}
	}
	bridgeEnv := pythonBridgeEnvWithDir(effectiveEnv, resolved.Executable, e.Cwd)
	exeIdentity := executableFingerprint(resolved.Executable)
	staticKey := warmWorkerKeyWithIdentity(resolved.Executable, resolved.Args, e.Cwd, bridgeEnv, exeIdentity)
	return resolvedPreflightRuntime{
		executable:   resolved.Executable,
		args:         resolved.Args,
		cwd:          e.Cwd,
		effectiveEnv: effectiveEnv,
		bridgeEnv:    bridgeEnv,
		exeIdentity:  exeIdentity,
		staticKey:    staticKey,
		useWarmPool:  len(e.Args) == 0 && len(extraArgs) == 0,
	}, nil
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
