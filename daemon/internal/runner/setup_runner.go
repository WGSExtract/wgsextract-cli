package runner

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// ErrSetupAlreadyRunning indicates another setup or uninstall is already active for the bundle workspace.
var ErrSetupAlreadyRunning = errors.New("Setup is already running for this bundle workspace.")

// SetupStep describes a step in manifest.setup.steps or manifest.uninstall.steps.
type SetupStep struct {
	ID                    string            `json:"id"`
	Kind                  string            `json:"kind"`
	Label                 string            `json:"label,omitempty"`
	Value                 string            `json:"value,omitempty"`
	Arguments             []string          `json:"arguments,omitempty"`
	Environment           map[string]string `json:"environment,omitempty"`
	WorkingDirectory      string            `json:"workingDirectory,omitempty"`
	Platforms             []string          `json:"platforms,omitempty"`
	Optional              bool              `json:"optional,omitempty"`
	RequiresAdmin         bool              `json:"requiresAdmin,omitempty"`
	ToolName              string            `json:"toolName,omitempty"`
	ToolVersion           string            `json:"toolVersion,omitempty"`
	ToolVersionFile       string            `json:"toolVersionFile,omitempty"`
	InstalledVersionFile  string            `json:"installedVersionFile,omitempty"`
	LegacyPixiVersionFile string            `json:"legacyPixiVersionFile,omitempty"`
}

// SetupCommand is the resolved setup command emitted in step-start events.
type SetupCommand struct {
	ID               string            `json:"id"`
	Label            string            `json:"label,omitempty"`
	Kind             string            `json:"kind"`
	Executable       string            `json:"executable"`
	Arguments        []string          `json:"arguments"`
	Environment      map[string]string `json:"environment"`
	WorkingDirectory string            `json:"workingDirectory"`
	Optional         bool              `json:"optional"`
	RequiresAdmin    bool              `json:"requiresAdmin"`
	Command          string            `json:"command"`
}

// SetupCommandResult is the outcome of a single setup step.
type SetupCommandResult struct {
	ProcessResult
	ID         string `json:"id"`
	Label      string `json:"label,omitempty"`
	Kind       string `json:"kind"`
	Command    string `json:"command"`
	Status     string `json:"status"`
	DurationMs int64  `json:"durationMs"`
}

// SetupSummary is the final summary emitted at the end of RunSetup/RunUninstall.
type SetupSummary struct {
	Status    string               `json:"status"`
	Results   []SetupCommandResult `json:"results"`
	Error     string               `json:"error,omitempty"`
	Preflight *PrecheckEvaluation  `json:"preflight,omitempty"`
}

// SetupEvent is streamed during setup and uninstall runs.
type SetupEvent struct {
	Type       string              `json:"type"`
	Step       *SetupCommand       `json:"step,omitempty"`
	ID         string              `json:"id,omitempty"`
	Stream     string              `json:"stream,omitempty"`
	Text       string              `json:"text,omitempty"`
	StepResult *SetupCommandResult `json:"stepResult,omitempty"`
	Summary    *SetupSummary       `json:"summary,omitempty"`
}

// MarshalJSON matches setup-runner.ts event schema (`result` field holds step result for step-complete and summary for complete).
func (e SetupEvent) MarshalJSON() ([]byte, error) {
	switch e.Type {
	case "step-start":
		return marshalMap(map[string]any{"type": e.Type, "step": e.Step})
	case "output":
		return marshalMap(map[string]any{"type": e.Type, "id": e.ID, "stream": e.Stream, "text": e.Text})
	case "step-complete":
		return marshalMap(map[string]any{"type": e.Type, "result": e.StepResult})
	case "complete":
		return marshalMap(map[string]any{"type": e.Type, "result": e.Summary})
	default:
		return marshalMap(map[string]any{"type": e.Type})
	}
}

func marshalMap(m map[string]any) ([]byte, error) {
	return json.Marshal(m)
}

// SetupEmit receives streaming setup events.
type SetupEmit func(event SetupEvent)

// SetupLocker enforces at most one active setup/uninstall per canonical bundle root.
type SetupLocker struct {
	mu     sync.Mutex
	active map[string]struct{}
}

// NewSetupLocker constructs a SetupLocker.
func NewSetupLocker() *SetupLocker {
	return &SetupLocker{active: make(map[string]struct{})}
}

// WithLock acquires an exclusive non-blocking lock for bundleRoot while fn runs.
func (l *SetupLocker) WithLock(bundleRoot string, fn func() error) error {
	key, err := filepath.Abs(bundleRoot)
	if err != nil {
		key = bundleRoot
	}
	l.mu.Lock()
	if _, busy := l.active[key]; busy {
		l.mu.Unlock()
		return ErrSetupAlreadyRunning
	}
	l.active[key] = struct{}{}
	l.mu.Unlock()
	defer func() {
		l.mu.Lock()
		delete(l.active, key)
		l.mu.Unlock()
	}()
	return fn()
}

// SetupStepsForPlatform filters steps to those applicable on the given GOOS (defaults to runtime.GOOS).
func SetupStepsForPlatform(steps []SetupStep, goos string) []SetupStep {
	if goos == "" {
		goos = runtime.GOOS
	}
	cur := SetupPlatformForOS(goos)
	out := make([]SetupStep, 0, len(steps))
	for _, step := range steps {
		if stepAppliesToPlatform(step.Platforms, cur) {
			out = append(out, step)
		}
	}
	return out
}

func stepAppliesToPlatform(platforms []string, cur string) bool {
	if len(platforms) == 0 {
		return true
	}
	for _, p := range platforms {
		switch p {
		case cur:
			return true
		case "posix":
			if cur == "macos" || cur == "linux" {
				return true
			}
		case "darwin":
			if cur == "macos" {
				return true
			}
		}
	}
	return false
}

// SetupCommandForStep resolves a SetupStep into an executable SetupCommand.
func SetupCommandForStep(step SetupStep, bundleRoot, usersWorkspace, appDataDir string) (SetupCommand, error) {
	workingDir := bundleRoot
	if step.WorkingDirectory != "" {
		var err error
		workingDir, err = ResolveBundlePath(step.WorkingDirectory, bundleRoot)
		if err != nil {
			return SetupCommand{}, err
		}
	}
	env := make(map[string]string, len(step.Environment))
	for k, v := range step.Environment {
		env[k] = ExpandPathTokens(v, bundleRoot, usersWorkspace, appDataDir, "")
	}
	val := ExpandPathTokens(step.Value, bundleRoot, usersWorkspace, appDataDir, "")
	args := make([]string, len(step.Arguments))
	for i, a := range step.Arguments {
		args[i] = ExpandPathTokens(a, bundleRoot, usersWorkspace, appDataDir, "")
	}

	var (
		execPath string
		execArgs []string
	)
	switch step.Kind {
	case "pathTool":
		execPath = "/usr/bin/env"
		execArgs = []string{"which", val}
	case "homebrewPackage":
		execPath = "/usr/bin/env"
		execArgs = []string{"brew", "list", val}
	case "bundledScript", "setupScript":
		var err error
		execPath, err = ResolvePlatformScriptPath(step.Value, bundleRoot)
		if err != nil {
			return SetupCommand{}, err
		}
		execArgs = args
	case "pixiInstall":
		execPath = "/usr/bin/env"
		execArgs = append([]string{"pixi", "install"}, args...)
	case "pixiRun":
		execPath = "/usr/bin/env"
		execArgs = append([]string{"pixi", "run", val}, args...)
	default:
		return SetupCommand{}, fmt.Errorf("Unsupported setup step kind: %s", step.Kind)
	}

	display, err := PlatformCommand(execPath, execArgs)
	if err != nil {
		return SetupCommand{}, err
	}
	return SetupCommand{
		ID:               step.ID,
		Label:            step.Label,
		Kind:             step.Kind,
		Executable:       display.Executable,
		Arguments:        display.Args,
		Environment:      env,
		WorkingDirectory: workingDir,
		Optional:         step.Optional,
		RequiresAdmin:    step.RequiresAdmin,
		Command:          CommandLine(display.Executable, display.Args),
	}, nil
}

// SetupRunOptions configures RunSetup and RunUninstall.
type SetupRunOptions struct {
	UsersWorkspace string
	AppDataDir     string
	Labels         map[string]string
	Locker         *SetupLocker
	// TransformArgs optionally adjusts step arguments before execution (for example appending --allow-large-download).
	TransformArgs func(executable string, args []string) ([]string, error)
}

// RunSetup executes manifest.setup.steps for the current platform with disk-space preflight and per-workspace lock.
func RunSetup(
	ctx context.Context,
	manifest *BundleManifest,
	bundleRoot string,
	pm *ProcessManager,
	emit SetupEmit,
	opts SetupRunOptions,
) (SetupSummary, error) {
	run := func() (SetupSummary, error) {
		preflight, err := EvaluateSetupInstallSizePrecheck(ctx, manifest, opts.Labels, bundleRoot)
		if err != nil {
			return SetupSummary{}, err
		}
		if preflight != nil && preflight.Severity == "warning" {
			summary := SetupSummary{
				Status:    "failed",
				Results:   []SetupCommandResult{},
				Error:     preflight.Message,
				Preflight: preflight,
			}
			if emit != nil {
				emit(SetupEvent{Type: "complete", Summary: &summary})
			}
			return summary, nil
		}
		var steps []SetupStep
		if manifest != nil && manifest.Setup != nil {
			steps = SetupStepsForPlatform(manifest.Setup.Steps, "")
		}
		return runStepSet(ctx, steps, bundleRoot, pm, emit, opts)
	}
	if opts.Locker != nil {
		var summary SetupSummary
		var runErr error
		if err := opts.Locker.WithLock(bundleRoot, func() error {
			summary, runErr = run()
			return runErr
		}); err != nil {
			return summary, err
		}
		return summary, nil
	}
	return run()
}

// RunUninstall executes manifest.uninstall.steps for the current platform with per-workspace lock.
func RunUninstall(
	ctx context.Context,
	manifest *BundleManifest,
	bundleRoot string,
	pm *ProcessManager,
	emit SetupEmit,
	opts SetupRunOptions,
) (SetupSummary, error) {
	run := func() (SetupSummary, error) {
		var steps []SetupStep
		if manifest != nil && manifest.Uninstall != nil {
			steps = SetupStepsForPlatform(manifest.Uninstall.Steps, "")
		}
		return runStepSet(ctx, steps, bundleRoot, pm, emit, opts)
	}
	if opts.Locker != nil {
		var summary SetupSummary
		var runErr error
		if err := opts.Locker.WithLock(bundleRoot, func() error {
			summary, runErr = run()
			return runErr
		}); err != nil {
			return summary, err
		}
		return summary, nil
	}
	return run()
}

func runStepSet(
	ctx context.Context,
	steps []SetupStep,
	bundleRoot string,
	pm *ProcessManager,
	emit SetupEmit,
	opts SetupRunOptions,
) (SetupSummary, error) {
	if pm == nil {
		return SetupSummary{}, errors.New("process manager is nil")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	var emitMu sync.Mutex
	safeEmit := func(ev SetupEvent) {
		if emit == nil {
			return
		}
		emitMu.Lock()
		emit(ev)
		emitMu.Unlock()
	}

	results := make([]SetupCommandResult, 0, len(steps))
	for _, step := range steps {
		if err := ctx.Err(); err != nil {
			return SetupSummary{}, errors.New("Setup cancelled.")
		}
		cmd, err := SetupCommandForStep(step, bundleRoot, opts.UsersWorkspace, opts.AppDataDir)
		if err != nil {
			return SetupSummary{}, err
		}
		cmdCopy := cmd
		safeEmit(SetupEvent{Type: "step-start", Step: &cmdCopy})

		args := cmd.Arguments
		if opts.TransformArgs != nil {
			args, err = opts.TransformArgs(cmd.Executable, args)
			if err != nil {
				return SetupSummary{}, err
			}
		}

		started := time.Now()
		stepEnv := MergeEnvironment(nil, cmd.Environment, BundleEnvironment(bundleRoot, opts.UsersWorkspace, opts.AppDataDir))
		runOpts := RunOptions{
			Cwd: cmd.WorkingDirectory,
			Env: stepEnv,
			OnStdout: func(text string) {
				safeEmit(SetupEvent{Type: "output", ID: cmd.ID, Stream: "stdout", Text: text})
			},
			OnStderr: func(text string) {
				safeEmit(SetupEvent{Type: "output", ID: cmd.ID, Stream: "stderr", Text: text})
			},
		}
		if cmd.RequiresAdmin && runtime.GOOS == "windows" {
			runOpts.RequiresAdmin = true
			runOpts.ElevatedEnv = envSliceToMap(stepEnv)
		}
		res, err := pm.Run(ctx, cmd.Executable, args, runOpts)
		if err != nil {
			return SetupSummary{}, err
		}

		durMs := time.Since(started).Milliseconds()
		if durMs < 0 {
			durMs = 0
		}
		status := "failed"
		if res.ExitCode != nil && *res.ExitCode == 0 {
			status = "ok"
		} else if step.Optional {
			status = "warning"
		}
		stepRes := SetupCommandResult{
			ProcessResult: res,
			ID:            cmd.ID,
			Label:         cmd.Label,
			Kind:          cmd.Kind,
			Command:       cmd.Command,
			Status:        status,
			DurationMs:    durMs,
		}
		results = append(results, stepRes)
		resCopy := stepRes
		safeEmit(SetupEvent{Type: "step-complete", StepResult: &resCopy})
		if status == "failed" && !step.Optional {
			break
		}
	}

	overall := "ok"
	for _, r := range results {
		if r.Status == "failed" {
			overall = "failed"
			break
		}
		if r.Status == "warning" {
			overall = "warning"
		}
	}
	summary := SetupSummary{Status: overall, Results: results}
	safeEmit(SetupEvent{Type: "complete", Summary: &summary})
	return summary, nil
}

func envSliceToMap(env []string) map[string]string {
	out := make(map[string]string, len(env))
	for _, entry := range env {
		if k, v, ok := strings.Cut(entry, "="); ok && k != "" {
			out[k] = v
		}
	}
	return out
}

// ExpectedToolVersion resolves the bundle's pinned version for a setup step from
// step.ToolVersion or step.ToolVersionFile inside bundleRoot.
func ExpectedToolVersion(step SetupStep, bundleRoot string) string {
	if v := strings.TrimSpace(step.ToolVersion); v != "" {
		return v
	}
	if step.ToolVersionFile == "" || bundleRoot == "" {
		return ""
	}
	data, err := confined.ReadRegularInRootNoFollow(context.Background(), bundleRoot, step.ToolVersionFile, 64*1024, nil)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(data))
}

// InstalledToolVersion reads the installed version marker for a setup step, falling back to
// LegacyPixiVersionFile (pixi.toml workspace/project version) for pre-0.8.11 installs.
func InstalledToolVersion(step SetupStep, bundleRoot, usersWorkspace, appDataDir string) string {
	if step.InstalledVersionFile == "" {
		return ""
	}
	markerPath := ExpandPathTokens(step.InstalledVersionFile, bundleRoot, usersWorkspace, appDataDir, "")
	data, err := os.ReadFile(markerPath)
	if err == nil {
		return strings.TrimSpace(string(data))
	}
	if !errors.Is(err, os.ErrNotExist) || step.LegacyPixiVersionFile == "" {
		return ""
	}
	pixiPath := ExpandPathTokens(step.LegacyPixiVersionFile, bundleRoot, usersWorkspace, appDataDir, "")
	raw, perr := os.ReadFile(pixiPath)
	if perr != nil {
		return ""
	}
	var doc map[string]any
	if uerr := toml.Unmarshal(raw, &doc); uerr != nil || doc == nil {
		return ""
	}
	for _, section := range []string{"workspace", "project"} {
		if tbl, ok := doc[section].(map[string]any); ok {
			if ver, ok := tbl["version"].(string); ok && strings.TrimSpace(ver) != "" {
				return "v" + strings.TrimSpace(ver)
			}
		}
	}
	return ""
}

// HasStaleSetupTools reports whether any platform setup step's managed tool is missing
// or no longer matches the bundle's pinned version (matching forgetSetupWithStaleTools in setup-runner.ts).
func HasStaleSetupTools(manifest *BundleManifest, bundleRoot, usersWorkspace, appDataDir string) bool {
	if manifest == nil || manifest.Setup == nil {
		return false
	}
	for _, step := range SetupStepsForPlatform(manifest.Setup.Steps, "") {
		if step.Kind == "pathTool" {
			tool := ExpandPathTokens(step.Value, bundleRoot, usersWorkspace, appDataDir, "")
			if filepath.IsAbs(tool) {
				if _, err := os.Stat(tool); err != nil {
					return true
				}
			}
		}
		if step.InstalledVersionFile != "" {
			expected := ExpectedToolVersion(step, bundleRoot)
			if expected != "" && InstalledToolVersion(step, bundleRoot, usersWorkspace, appDataDir) != expected {
				return true
			}
		}
	}
	return false
}
