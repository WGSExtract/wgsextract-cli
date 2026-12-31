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
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	maxVersionMarkerBytes int64 = 64 * 1024 // 64 KiB
	maxLegacyPixiBytes    int64 = 1 << 20   // 1 MiB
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

// MarshalJSON encodes the setup event wire schema (`result` field holds step result for step-complete and summary for complete).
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

// Running reports setup work in any window using this bundle.
func (l *SetupLocker) Running(bundleRoot string) bool {
	key, err := filepath.Abs(bundleRoot)
	if err != nil {
		key = bundleRoot
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	_, busy := l.active[key]
	return busy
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
	return setupCommandForStep(step, bundleRoot, bundleRoot, usersWorkspace, appDataDir)
}

func setupCommandForStep(step SetupStep, scriptRoot, bundleRoot, usersWorkspace, appDataDir string) (SetupCommand, error) {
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
		execPath, err = ResolvePlatformScriptPath(step.Value, scriptRoot)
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
	uninstall      bool
	// scriptRoot, if set, is the bundle whose scripts run; paths and data still
	// belong to the workspace passed as bundleRoot.
	scriptRoot string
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
		if len(steps) != 0 && pm != nil {
			// The reference installer reads the user's config. Initialize it
			// under the setup lock before any step chooses a destination.
			if err := bootstrapBundleConfigFiles(ctx, manifest, bundleRoot, opts.UsersWorkspace, opts.AppDataDir, pm); err != nil {
				return SetupSummary{}, err
			}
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
	opts.uninstall = true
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

// uninstallPartialExitCode is how an uninstall script says it finished but kept
// files on purpose. Shells exit 2 for a script that is missing or doesn't parse,
// before any cleanup, so 2 is a failure like any other code. No release used 2:
// their scripts exit 1 when something is left, which also stops later removals.
const uninstallPartialExitCode = 10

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
		scriptRoot := opts.scriptRoot
		if scriptRoot == "" {
			scriptRoot = bundleRoot
		}
		cmd, err := setupCommandForStep(step, scriptRoot, bundleRoot, opts.UsersWorkspace, opts.AppDataDir)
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
		} else if opts.uninstall && res.ExitCode != nil && *res.ExitCode == uninstallPartialExitCode {
			status = "partial"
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
	var firstErr string
	for _, r := range results {
		if r.Status == "failed" {
			overall = "failed"
			firstErr = setupFailureSummary(r)
			break
		}
		if r.Status == "partial" {
			overall = "partial"
		} else if r.Status == "warning" && overall == "ok" {
			overall = "warning"
		}
	}
	summary := SetupSummary{Status: overall, Results: results, Error: firstErr}
	safeEmit(SetupEvent{Type: "complete", Summary: &summary})
	return summary, nil
}

const maxSetupFailureSummaryRunes = 500

func setupFailureSummary(res SetupCommandResult) string {
	if msg := extractSetupErrorMessage(res.Stderr, false); msg != "" {
		return msg
	}
	return extractSetupErrorMessage(res.Stdout, true)
}

func extractSetupErrorMessage(raw string, requireErrorPrefix bool) string {
	if strings.TrimSpace(raw) == "" {
		return ""
	}
	normalized := strings.ReplaceAll(raw, "\r\n", "\n")
	normalized = strings.ReplaceAll(normalized, "\r", "\n")
	var lines []string
	for _, line := range strings.Split(normalized, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed != "" {
			lines = append(lines, trimmed)
		}
	}
	if len(lines) == 0 {
		return ""
	}
	for i := len(lines) - 1; i >= 0; i-- {
		if body, ok := stripErrorPrefix(lines[i]); ok {
			parts := []string{body}
			for j := i + 1; j < len(lines) && j <= i+2; j++ {
				if _, isErr := stripErrorPrefix(lines[j]); isErr {
					break
				}
				parts = append(parts, lines[j])
			}
			return truncateRunes(strings.Join(parts, " "), maxSetupFailureSummaryRunes)
		}
	}
	if requireErrorPrefix {
		return ""
	}
	return truncateRunes(lines[len(lines)-1], maxSetupFailureSummaryRunes)
}

func stripErrorPrefix(line string) (string, bool) {
	if !strings.HasPrefix(strings.ToLower(line), "error:") {
		return "", false
	}
	body := strings.TrimSpace(line[len("error:"):])
	if body == "" {
		return "", false
	}
	return body, true
}

func truncateRunes(text string, limit int) string {
	runes := []rune(text)
	if len(runes) <= limit {
		return text
	}
	if limit <= 1 {
		return string(runes[:limit])
	}
	return strings.TrimSpace(string(runes[:limit-1])) + "…"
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
	return ExpectedToolVersionWithOptions(context.Background(), step, bundleRoot, nil)
}

// ExpectedToolVersionWithOptions resolves the bundle's pinned version using an offline-aware bounded read.
func ExpectedToolVersionWithOptions(
	ctx context.Context,
	step SetupStep,
	bundleRoot string,
	isOnlineOnly func(context.Context, string) (bool, error),
) string {
	if ctx != nil && ctx.Err() != nil {
		return ""
	}
	if v := strings.TrimSpace(step.ToolVersion); v != "" {
		return v
	}
	if step.ToolVersionFile == "" || bundleRoot == "" {
		return ""
	}
	data, err := confined.ReadRegularInRootNoFollow(ctx, bundleRoot, step.ToolVersionFile, maxVersionMarkerBytes, isOnlineOnly)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(data))
}

func resolveVersionProbeRootAndRel(targetPath, bundleRoot, usersWorkspace, appDataDir string) (rootDir, relSlash string, ok bool) {
	if strings.TrimSpace(targetPath) == "" {
		return "", "", false
	}
	if !filepath.IsAbs(targetPath) {
		if bundleRoot == "" {
			return "", "", false
		}
		return bundleRoot, filepath.ToSlash(targetPath), true
	}
	absTarget, err := filepath.Abs(targetPath)
	if err != nil {
		return "", "", false
	}

	effectiveAppData := appDataDir
	if effectiveAppData == "" {
		effectiveAppData = AppSupportDirectory()
	}
	effectiveWorkspace := usersWorkspace
	if effectiveWorkspace == "" {
		effectiveWorkspace = bundleRoot
	}
	home, _ := os.UserHomeDir()
	configHome := os.Getenv("XDG_CONFIG_HOME")
	if configHome == "" && home != "" {
		configHome = filepath.Join(home, ".config")
	}
	appSupport := ApplicationSupportDirectory()

	for _, candidate := range []string{effectiveAppData, bundleRoot, effectiveWorkspace, appSupport, configHome, home} {
		if strings.TrimSpace(candidate) == "" {
			continue
		}
		absRoot, aerr := filepath.Abs(candidate)
		if aerr != nil {
			continue
		}
		rel, rerr := filepath.Rel(absRoot, absTarget)
		if rerr == nil && rel != "." && rel != ".." &&
			!strings.HasPrefix(rel, ".."+string(filepath.Separator)) &&
			!filepath.IsAbs(rel) {
			return absRoot, filepath.ToSlash(rel), true
		}
	}

	parent := filepath.Dir(absTarget)
	base := filepath.Base(absTarget)
	if parent == "" || parent == absTarget || base == "" || base == "." || base == ".." {
		return "", "", false
	}
	return parent, base, true
}

func readVersionProbeFile(
	ctx context.Context,
	targetPath, bundleRoot, usersWorkspace, appDataDir string,
	maxBytes int64,
	isOnlineOnly func(context.Context, string) (bool, error),
) ([]byte, error) {
	rootDir, relSlash, ok := resolveVersionProbeRootAndRel(targetPath, bundleRoot, usersWorkspace, appDataDir)
	if !ok {
		return nil, os.ErrNotExist
	}
	return confined.ReadRegularInRootNoFollow(ctx, rootDir, relSlash, maxBytes, isOnlineOnly)
}

// InstalledToolVersion reads the installed version marker for a setup step, falling back to
// LegacyPixiVersionFile (pixi.toml workspace/project version) for pre-0.8.11 installs.
func InstalledToolVersion(step SetupStep, bundleRoot, usersWorkspace, appDataDir string) string {
	return InstalledToolVersionWithOptions(context.Background(), step, bundleRoot, usersWorkspace, appDataDir, nil)
}

// InstalledToolVersionWithOptions reads the installed version marker (and optional legacy pixi.toml fallback)
// using bounded, symlink-refusing, offline-aware reads.
func InstalledToolVersionWithOptions(
	ctx context.Context,
	step SetupStep,
	bundleRoot, usersWorkspace, appDataDir string,
	isOnlineOnly func(context.Context, string) (bool, error),
) string {
	if ctx != nil && ctx.Err() != nil {
		return ""
	}
	if step.InstalledVersionFile == "" {
		return ""
	}
	markerPath := ExpandPathTokens(step.InstalledVersionFile, bundleRoot, usersWorkspace, appDataDir, "")
	data, err := readVersionProbeFile(ctx, markerPath, bundleRoot, usersWorkspace, appDataDir, maxVersionMarkerBytes, isOnlineOnly)
	if err == nil {
		return strings.TrimSpace(string(data))
	}
	if (ctx != nil && ctx.Err() != nil) || !errors.Is(err, os.ErrNotExist) || step.LegacyPixiVersionFile == "" {
		return ""
	}
	pixiPath := ExpandPathTokens(step.LegacyPixiVersionFile, bundleRoot, usersWorkspace, appDataDir, "")
	raw, perr := readVersionProbeFile(ctx, pixiPath, bundleRoot, usersWorkspace, appDataDir, maxLegacyPixiBytes, isOnlineOnly)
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

func isContextProbeErr(err error) bool {
	return errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded)
}

// HasStaleSetupTools reports whether any platform setup step's managed tool is missing
// or no longer matches the bundle's pinned version.
func HasStaleSetupTools(manifest *BundleManifest, bundleRoot, usersWorkspace, appDataDir string) bool {
	return HasStaleSetupToolsWithOptions(context.Background(), manifest, bundleRoot, usersWorkspace, appDataDir, nil)
}

// HasStaleSetupToolsWithOptions reports whether any platform setup step's managed tool is missing,
// online-only/unreadable, or no longer matches the bundle's pinned version.
// Context cancellation or deadline expiry aborts probing and returns false rather than treating
// an aborted probe as stale tools.
func HasStaleSetupToolsWithOptions(
	ctx context.Context,
	manifest *BundleManifest,
	bundleRoot, usersWorkspace, appDataDir string,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	if manifest == nil || manifest.Setup == nil {
		return false
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil {
		return false
	}
	baseCheckOnline := isOnlineOnly
	if baseCheckOnline == nil {
		baseCheckOnline = dataless.IsOnlineOnlyPath
	}
	var probeCanceled bool
	checkOnline := func(c context.Context, p string) (bool, error) {
		if c.Err() != nil {
			probeCanceled = true
			return false, c.Err()
		}
		online, err := baseCheckOnline(c, p)
		if isContextProbeErr(err) || c.Err() != nil {
			probeCanceled = true
			if err == nil {
				err = c.Err()
			}
			return false, err
		}
		return online, err
	}
	for _, step := range SetupStepsForPlatform(manifest.Setup.Steps, "") {
		if probeCanceled || ctx.Err() != nil {
			return false
		}
		if step.Kind == "pathTool" {
			tool := ExpandPathTokens(step.Value, bundleRoot, usersWorkspace, appDataDir, "")
			if filepath.IsAbs(tool) {
				if _, err := os.Stat(tool); err != nil {
					if ctx.Err() != nil {
						return false
					}
					return true
				}
				online, oerr := checkOnline(ctx, tool)
				if probeCanceled || isContextProbeErr(oerr) || ctx.Err() != nil {
					return false
				}
				if oerr != nil || online {
					return true
				}
			}
		}
		if step.InstalledVersionFile != "" {
			expected := ExpectedToolVersionWithOptions(ctx, step, bundleRoot, checkOnline)
			if probeCanceled || ctx.Err() != nil {
				return false
			}
			if expected != "" {
				installed := InstalledToolVersionWithOptions(ctx, step, bundleRoot, usersWorkspace, appDataDir, checkOnline)
				if probeCanceled || ctx.Err() != nil {
					return false
				}
				if installed != expected {
					return true
				}
			}
		}
	}
	if probeCanceled || ctx.Err() != nil {
		return false
	}
	return false
}
