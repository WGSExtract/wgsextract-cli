package runner

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	defaultDataSourceTimeoutUnix    = 15 * time.Second
	defaultDataSourceTimeoutWindows = 60 * time.Second
)

// DefaultDataSourceTimeoutForOS returns the platform default timeout for bundle
// data sources (60s on Windows where bundle scripts start through PowerShell, 15s elsewhere).
func DefaultDataSourceTimeoutForOS(goos string) time.Duration {
	if goos == "windows" {
		return defaultDataSourceTimeoutWindows
	}
	return defaultDataSourceTimeoutUnix
}

// DefaultDataSourceTimeout returns the default data-source timeout for the current OS.
func DefaultDataSourceTimeout() time.Duration {
	return DefaultDataSourceTimeoutForOS(runtime.GOOS)
}

var (
	missingRuntimePattern = regexp.MustCompile(`(?m)^(?:Error: )?(?:WGS Extract (?:bundle )?runtime is not installed at |WGS Extract CLI setup has not finished[: (]|WGS Extract's tools are missing from |Cannot activate WGS Extract's runtime: .*\. Run Setup again\.)`)
	missingPixiPattern    = regexp.MustCompile(`(?m)(?:^|: )Pixi was not found\. Run the WGS Extract setup action again\.\s*$`)

	// ErrOnlineOnlyInput indicates an action input file is an unhydrated cloud placeholder.
	ErrOnlineOnlyInput = errors.New("input file is online-only (cloud placeholder)")
	// ErrMissingArguments indicates required command placeholders resolved empty.
	ErrMissingArguments = errors.New("missing required command arguments")
)

// ActionSpec defines an executable Classic UI action.
type ActionSpec struct {
	ID                                string          `json:"id"`
	Title                             string          `json:"title,omitempty"`
	Role                              string          `json:"role,omitempty"`
	Quiet                             bool            `json:"quiet,omitempty"`
	PrimaryInput                      string          `json:"primaryInput,omitempty"`
	ResultCard                        bool            `json:"resultCard,omitempty"`
	OpenOutput                        []string        `json:"openOutput,omitempty"`
	ViewerInput                       string          `json:"viewerInput,omitempty"`
	Confirm                           map[string]any  `json:"confirm,omitempty"`
	Command                           *CommandSpec    `json:"command,omitempty"`
	VisibleWhen                       []ConditionSpec `json:"visibleWhen,omitempty"`
	DisabledWhen                      []ConditionSpec `json:"disabledWhen,omitempty"`
	DisabledTooltip                   string          `json:"disabledTooltip,omitempty"`
	PrerequisiteArguments             []string        `json:"prerequisiteArguments,omitempty"`
	AllowContinueWithoutPrerequisites bool            `json:"allowContinueWithoutPrerequisites,omitempty"`
	Precheck                          *PrecheckSpec   `json:"precheck,omitempty"`
	ServerOperation                   map[string]any  `json:"serverOperation,omitempty"`
}

// PrecheckSpec mirrors an action's precheck declaration.
type PrecheckSpec struct {
	DiskSpaceGB    string `json:"diskSpaceGB,omitempty"`
	DiskSpacePath  string `json:"diskSpacePath,omitempty"`
	WarningMessage string `json:"warningMessage,omitempty"`
}

// PrecheckEvaluation is the JSON response returned by /api/precheck.
type PrecheckEvaluation struct {
	Severity    string  `json:"severity"`
	Title       string  `json:"title"`
	Message     string  `json:"message"`
	RequiredGB  float64 `json:"requiredGB"`
	AvailableGB float64 `json:"availableGB"`
	Path        string  `json:"path"`
	PathLabel   string  `json:"pathLabel"`
}

// DataSourceTransformSpec declares a built-in Classic transform module/export.
type DataSourceTransformSpec struct {
	Module string `json:"module"`
	Export string `json:"export"`
}

// DataSourceSpec defines a Classic UI manifest dataSource.
type DataSourceSpec struct {
	Path              string                   `json:"path"`
	Arguments         []string                 `json:"arguments,omitempty"`
	OptionalArguments [][]string               `json:"optionalArguments,omitempty"`
	Environment       map[string]string        `json:"environment,omitempty"`
	WorkingDirectory  string                   `json:"workingDirectory,omitempty"`
	TimeoutSeconds    float64                  `json:"timeoutSeconds,omitempty"`
	Transform         *DataSourceTransformSpec `json:"transform,omitempty"`
}

// DataSourceError matches Node's DataSourceError diagnostic object.
type DataSourceError struct {
	Code    string `json:"code"`
	Details string `json:"details"`
}

// DataSourceProcessError wraps a non-zero exit from a dataSource script with structured diagnostics.
type DataSourceProcessError struct {
	SourcePath string
	ExitCode   *int
	Stderr     string
	Diagnostic DataSourceError
}

func (e *DataSourceProcessError) Error() string {
	codeStr := "null"
	if e.ExitCode != nil {
		codeStr = strconv.Itoa(*e.ExitCode)
	}
	detail := e.Stderr
	if detail == "" {
		detail = "no stderr"
	}
	return fmt.Sprintf("Data source %s exited %s: %s", e.SourcePath, codeStr, detail)
}

// NewDataSourceProcessError classifies a non-zero data source exit into setup-required,
// command-unavailable, or load-failed.
func NewDataSourceProcessError(sourcePath string, exitCode *int, stderr string) *DataSourceProcessError {
	missingRuntime := missingRuntimePattern.MatchString(stderr) || missingPixiPattern.MatchString(stderr)
	code := "load-failed"
	if missingRuntime {
		code = "setup-required"
	} else if exitCode != nil && *exitCode == 127 {
		code = "command-unavailable"
	}
	errObj := &DataSourceProcessError{
		SourcePath: sourcePath,
		ExitCode:   exitCode,
		Stderr:     stderr,
	}
	details := strings.TrimSpace(stderr)
	if details == "" {
		details = errObj.Error()
	}
	errObj.Diagnostic = DataSourceError{
		Code:    code,
		Details: details,
	}
	return errObj
}

// ActionRunResult extends ProcessResult with timestamps, rendered command, and optional resultDocument.
type ActionRunResult struct {
	ProcessResult
	StartedAt               string                   `json:"startedAt"`
	FinishedAt              string                   `json:"finishedAt"`
	Command                 string                   `json:"command"`
	ResultDocument          *ResultDocument          `json:"resultDocument,omitempty"`
	HasResultDocument       bool                     `json:"-"`
	HistoryCardID           string                   `json:"historyCardID,omitempty"`
	LastResultDocumentPaths *LastResultDocumentPaths `json:"lastResultDocumentPaths,omitempty"`
}

// MarshalJSON preserves explicit `"resultDocument": null` when HasResultDocument is true and ResultDocument is nil.
func (r ActionRunResult) MarshalJSON() ([]byte, error) {
	m := map[string]any{
		"exitCode":        r.ExitCode,
		"signal":          nilIfEmpty(r.Signal),
		"stdout":          r.Stdout,
		"stderr":          r.Stderr,
		"stdoutTruncated": r.StdoutTruncated,
		"stderrTruncated": r.StderrTruncated,
		"startedAt":       r.StartedAt,
		"finishedAt":      r.FinishedAt,
		"command":         r.Command,
	}
	if r.HasResultDocument {
		m["resultDocument"] = r.ResultDocument
	}
	if r.HistoryCardID != "" {
		m["historyCardID"] = r.HistoryCardID
	}
	if r.LastResultDocumentPaths != nil {
		m["lastResultDocumentPaths"] = r.LastResultDocumentPaths
	}
	return json.Marshal(m)
}

func nilIfEmpty(s string) any {
	if s == "" {
		return nil
	}
	return s
}

// ActionEvent represents a streaming progress/output/completion event from RunAction.
type ActionEvent struct {
	Type         string           `json:"type"`
	Command      string           `json:"command,omitempty"`
	StartedAt    string           `json:"startedAt,omitempty"`
	JobID        string           `json:"jobID,omitempty"`
	HistoryJobID string           `json:"historyJobID,omitempty"`
	Stream       string           `json:"stream,omitempty"`
	Text         string           `json:"text,omitempty"`
	Result       *ActionRunResult `json:"result,omitempty"`
	Error        string           `json:"error,omitempty"`
}

// ActionEmit receives streamed ActionEvents during RunAction.
type ActionEmit func(event ActionEvent)

// ActionOptions configures RunAction behavior.
type ActionOptions struct {
	Manifest             *BundleManifest
	ResultSpec           *ResultDocumentSpec
	ExtraEnv             map[string]string
	UsersWorkspace       string
	AppDataDir           string
	Timeout              time.Duration
	ValidatePlaceholders bool
	// RejectOnlineOnlyInputs is kept for source compatibility; online-only rejection is
	// ALWAYS enforced server-side on every input path passed to the child.
	RejectOnlineOnlyInputs bool
	IsOnlineOnlyPath       OnlineOnlyCheckFunc
}

// RunAction executes a Classic manifest action via ProcessManager.
func RunAction(
	ctx context.Context,
	action ActionSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	emit ActionEmit,
	opts ActionOptions,
) (ActionRunResult, error) {
	if action.Command == nil || strings.TrimSpace(action.Command.Executable) == "" {
		return ActionRunResult{}, errors.New("Missing action command.")
	}
	if pm == nil {
		return ActionRunResult{}, errors.New("process manager is nil")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	if cmdCtx.BundleRootPath == "" {
		cmdCtx.BundleRootPath = bundleRoot
	}
	if cmdCtx.UsersWorkspacePath == "" && opts.UsersWorkspace != "" {
		cmdCtx.UsersWorkspacePath = opts.UsersWorkspace
	}
	if cmdCtx.HomePath == "" {
		if home, err := os.UserHomeDir(); err == nil {
			cmdCtx.HomePath = home
		}
	}

	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, isOnlineOnly)
	if err != nil {
		return ActionRunResult{}, err
	}

	if opts.ValidatePlaceholders {
		if missing := MissingPlaceholders(*action.Command, resolvedCtx); len(missing) > 0 {
			return ActionRunResult{}, fmt.Errorf("%w: %s", ErrMissingArguments, strings.Join(missing, ", "))
		}
	}

	if err := ValidateRenderedArguments(opts.Manifest, *action.Command, resolvedCtx); err != nil {
		return ActionRunResult{}, err
	}

	var docDir, docPath string
	if opts.ResultSpec != nil && ResultDocumentInFile(opts.ResultSpec) {
		docDir, err = os.MkdirTemp("", "wgsextract-gui-result-*")
		if err != nil {
			return ActionRunResult{}, fmt.Errorf("create temp result dir: %w", err)
		}
		defer os.RemoveAll(docDir)
		docPath = filepath.Join(docDir, "result.json")
	}

	cmdWithResult := CommandWithResultArguments(*action.Command, opts.ResultSpec, docPath, action.ResultCard)
	rendered := RenderedCommand(cmdWithResult, resolvedCtx)

	executable, err := ResolveConfinedExecutable(action.Command.Executable, rendered.Executable, bundleRoot)
	if err != nil {
		return ActionRunResult{}, err
	}

	// Server-side online-only enforcement on EVERY actual input path passed to the child
	// (including multi-path lists, selectedPath.*, secondary paths, and rendered arguments),
	// failing closed on metadata errors.
	if err := CheckCommandInputsOnlineOnly(ctx, action.Command, resolvedCtx, executable, rendered.Arguments, bundleRoot, isOnlineOnly); err != nil {
		return ActionRunResult{}, err
	}

	display, err := PlatformCommand(executable, rendered.Arguments)
	if err != nil {
		return ActionRunResult{}, err
	}

	var emitMu sync.Mutex
	safeEmit := func(ev ActionEvent) {
		if emit == nil {
			return
		}
		emitMu.Lock()
		emit(ev)
		emitMu.Unlock()
	}

	startedAt := time.Now().UTC().Format(time.RFC3339Nano)
	cmdLineStr := CommandLine(display.Executable, display.Args)
	safeEmit(ActionEvent{
		Type:      "start",
		Command:   cmdLineStr,
		StartedAt: startedAt,
	})

	documentOnStdout := opts.ResultSpec != nil && docDir == ""
	runOpts := RunOptions{
		Cwd:     bundleRoot,
		Env:     MergeEnvironment(nil, BundleEnvironment(bundleRoot, opts.UsersWorkspace, opts.AppDataDir), opts.ExtraEnv),
		Timeout: opts.Timeout,
		OnStderr: func(text string) {
			safeEmit(ActionEvent{Type: "output", Stream: "stderr", Text: text})
		},
	}
	if !documentOnStdout {
		runOpts.OnStdout = func(text string) {
			safeEmit(ActionEvent{Type: "output", Stream: "stdout", Text: text})
		}
	}

	procRes, err := pm.Run(ctx, executable, rendered.Arguments, runOpts)
	if err != nil {
		return ActionRunResult{}, err
	}

	actionRes := ActionRunResult{
		ProcessResult: procRes,
		StartedAt:     startedAt,
		FinishedAt:    time.Now().UTC().Format(time.RFC3339Nano),
		Command:       cmdLineStr,
	}

	if opts.ResultSpec != nil {
		actionRes.HasResultDocument = true
		if docDir != "" {
			if raw, rerr := os.ReadFile(docPath); rerr == nil {
				actionRes.ResultDocument = ParseResultDocumentText(string(raw), opts.ResultSpec.Format)
			}
		} else {
			actionRes.ResultDocument = ParseResultDocumentText(procRes.Stdout, opts.ResultSpec.Format)
			if actionRes.ResultDocument == nil && procRes.Stdout != "" {
				safeEmit(ActionEvent{Type: "output", Stream: "stdout", Text: procRes.Stdout})
			}
		}
	}

	resCopy := actionRes
	safeEmit(ActionEvent{Type: "complete", Result: &resCopy})
	return actionRes, nil
}

// CheckOnlineOnlyPath fails closed if filePath exists (not a directory) and is online-only
// or if metadata inspection fails with an error other than ENOENT/ENOTDIR.
func CheckOnlineOnlyPath(ctx context.Context, filePath, bundleRoot string, isOnlineOnly OnlineOnlyCheckFunc) error {
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	trimmed := strings.TrimSpace(filePath)
	if trimmed == "" || strings.Contains(trimmed, "://") {
		return nil
	}
	resolved := ResolveUserPath(trimmed, bundleRoot)
	info, err := os.Stat(resolved)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) || isNotDirError(err) || isNameTooLongError(err) {
			return nil
		}
		return fmt.Errorf("%w: %s", ErrOnlineOnlyInput, resolved)
	}
	if info.IsDir() {
		return nil
	}
	online, oerr := isOnlineOnly(ctx, resolved)
	if oerr != nil || online {
		return fmt.Errorf("%w: %s", ErrOnlineOnlyInput, resolved)
	}
	return nil
}

// CheckCommandInputsOnlineOnly verifies that neither executable nor any input path passed to
// the child (across all placeholders, selectedPath.*, .all/.extra lists, and rendered argv)
// is an online-only cloud placeholder, failing closed on metadata errors.
func CheckCommandInputsOnlineOnly(
	ctx context.Context,
	cmd *CommandSpec,
	resolvedCtx CommandContext,
	executable string,
	renderedArgs []string,
	bundleRoot string,
	isOnlineOnly OnlineOnlyCheckFunc,
) error {
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	checked := make(map[string]struct{})
	checkOne := func(candidate string) error {
		trimmed := strings.TrimSpace(candidate)
		if trimmed == "" || strings.Contains(trimmed, "://") {
			return nil
		}
		resolved := ResolveUserPath(trimmed, bundleRoot)
		if _, seen := checked[resolved]; seen {
			return nil
		}
		checked[resolved] = struct{}{}
		return CheckOnlineOnlyPath(ctx, resolved, bundleRoot, isOnlineOnly)
	}

	if executable != "" && (filepath.IsAbs(executable) || strings.ContainsAny(executable, `/\`)) {
		if err := checkOne(executable); err != nil {
			return err
		}
	}

	if cmd != nil {
		all := make([]string, 0, len(cmd.Arguments))
		all = append(all, cmd.Arguments...)
		for _, grp := range cmd.OptionalArguments {
			if len(expandOptionalGroup(grp, resolvedCtx)) == 0 {
				continue
			}
			all = append(all, grp...)
		}
		for _, p := range PlaceholdersIn(all) {
			for _, candidate := range placeholderPathsForCheck(resolvedCtx, p) {
				if err := checkOne(candidate); err != nil {
					return err
				}
			}
		}
	}

	for _, arg := range renderedArgs {
		if arg == "" {
			continue
		}
		val := arg
		if strings.HasPrefix(val, "-") {
			if _, rhs, hasEq := strings.Cut(val, "="); hasEq {
				val = rhs
			} else {
				continue
			}
		}
		if err := checkOne(val); err != nil {
			return err
		}
	}
	return nil
}

func placeholderPathsForCheck(ctx CommandContext, placeholder string) []string {
	if list, ok := contextPathList(ctx, placeholder); ok {
		return list
	}
	if strings.HasPrefix(placeholder, "selectedPath.") {
		parts := strings.Split(placeholder, ".")
		if len(parts) >= 2 {
			field := selectedPathField(ctx, parts[1])
			if field != "" {
				if len(parts) == 2 {
					return SplitPathList(rawContextValue(ctx, field))
				}
				if len(parts) == 5 && parts[2] == "for" && field == parts[3] && parts[4] != "" {
					return SplitPathList(rawContextValue(ctx, parts[4]))
				}
			}
		}
		return nil
	}
	if isServerOwnedPlaceholder(placeholder) {
		return nil
	}
	// Check raw value list so multi-path values are completely inspected.
	if raw := rawContextValue(ctx, placeholder); raw != nil {
		return SplitPathList(raw)
	}
	if v := ContextValue(ctx, placeholder); v != "" {
		return SplitPathList(v)
	}
	return nil
}

// DataSourceOptions configures RunDataSource and RunDataSourceScript.
type DataSourceOptions struct {
	Manifest         *BundleManifest
	Timeout          time.Duration
	UsersWorkspace   string
	AppDataDir       string
	ExtraEnv         map[string]string
	IsOnlineOnlyPath OnlineOnlyCheckFunc
}

// ValidateDataSourceSpec validates a manifest DataSourceSpec before execution.
func ValidateDataSourceSpec(spec *DataSourceSpec) error {
	if spec == nil || strings.TrimSpace(spec.Path) == "" {
		return errors.New("Missing data source path.")
	}
	if err := ValidateCommandExecutable(spec.Path); err != nil {
		return err
	}
	if spec.TimeoutSeconds < 0 || math.IsNaN(spec.TimeoutSeconds) || math.IsInf(spec.TimeoutSeconds, 0) || (spec.TimeoutSeconds > 0 && (spec.TimeoutSeconds*float64(time.Second) < 1 || spec.TimeoutSeconds*float64(time.Second) >= float64(math.MaxInt64))) {
		return fmt.Errorf("Data source %s timeoutSeconds must be a positive number.", spec.Path)
	}
	if spec.Transform != nil {
		if strings.TrimSpace(spec.Transform.Module) == "" || strings.TrimSpace(spec.Transform.Export) == "" {
			return fmt.Errorf("Data source %s transform needs a module and an export.", spec.Path)
		}
		if !classic.HasBuiltinTransform(spec.Transform.Module, spec.Transform.Export) {
			return fmt.Errorf("Data source transform %s has no function %s.", spec.Transform.Module, spec.Transform.Export)
		}
	}
	return nil
}

// RunDataSourceScript executes a dataSource script and returns its raw stdout and transform metadata.
func RunDataSourceScript(
	ctx context.Context,
	spec *DataSourceSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	opts DataSourceOptions,
) (sourcePath string, stdout string, transform *DataSourceTransformSpec, err error) {
	if err := ValidateDataSourceSpec(spec); err != nil {
		return "", "", nil, err
	}
	if pm == nil {
		return "", "", nil, errors.New("process manager is nil")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	executable, err := ResolvePlatformScriptPath(spec.Path, bundleRoot)
	if err != nil {
		return "", "", nil, err
	}
	workingDir := bundleRoot
	if spec.WorkingDirectory != "" {
		workingDir, err = ResolveBundlePath(spec.WorkingDirectory, bundleRoot)
		if err != nil {
			return "", "", nil, err
		}
	}

	if cmdCtx.BundleRootPath == "" {
		cmdCtx.BundleRootPath = bundleRoot
	}
	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, isOnlineOnly)
	if err != nil {
		return "", "", nil, err
	}

	dsCmd := CommandSpec{
		Executable:        spec.Path,
		Arguments:         spec.Arguments,
		OptionalArguments: spec.OptionalArguments,
	}
	if err := ValidateRenderedArguments(opts.Manifest, dsCmd, resolvedCtx); err != nil {
		return "", "", nil, err
	}
	rendered := RenderedCommand(dsCmd, resolvedCtx)

	if err := CheckCommandInputsOnlineOnly(ctx, &dsCmd, resolvedCtx, executable, rendered.Arguments, bundleRoot, isOnlineOnly); err != nil {
		return "", "", nil, err
	}

	envOverrides := BundleEnvironment(bundleRoot, opts.UsersWorkspace, opts.AppDataDir)
	envOverrides["WGSEXTRACT_GUI_DATA_SOURCE"] = "1"
	for k, v := range cmdCtx.FieldValues {
		if v != nil {
			envOverrides["WGSEXTRACT_GUI_FIELD_"+EnvironmentKey(k)] = scalarString(v)
		}
	}
	for k, v := range cmdCtx.ConfigValues {
		if v != nil {
			envOverrides["WGSEXTRACT_GUI_CONFIG_"+EnvironmentKey(k)] = scalarString(v)
		}
	}
	for k, v := range spec.Environment {
		envOverrides[k] = Interpolate(v, resolvedCtx)
	}
	for k, v := range opts.ExtraEnv {
		envOverrides[k] = v
	}

	timeout := opts.Timeout
	if timeout <= 0 {
		if spec.TimeoutSeconds > 0 {
			timeout = time.Duration(spec.TimeoutSeconds * float64(time.Second))
		} else {
			timeout = DefaultDataSourceTimeout()
		}
	}

	res, err := pm.Run(ctx, executable, rendered.Arguments, RunOptions{
		Cwd:            workingDir,
		Env:            MergeEnvironment(nil, envOverrides),
		Timeout:        timeout,
		MaxOutputBytes: classic.MaxTransformInputBytes,
	})
	if err != nil {
		return "", "", nil, err
	}
	if res.ExitCode == nil || *res.ExitCode != 0 {
		return "", "", nil, NewDataSourceProcessError(spec.Path, res.ExitCode, res.Stderr)
	}
	if res.StdoutTruncated {
		return "", "", nil, fmt.Errorf("Data source %s stdout was truncated.", spec.Path)
	}
	return spec.Path, res.Stdout, spec.Transform, nil
}

// DecodeDataSourceStdout transforms or parses raw stdout from a dataSource command.
func DecodeDataSourceStdout(sourcePath, stdout string, transform *DataSourceTransformSpec) (map[string]any, error) {
	if transform != nil {
		return classic.ApplyTransform(sourcePath, transform.Module, transform.Export, []byte(stdout))
	}
	trimmed := strings.TrimSpace(stdout)
	if trimmed == "" {
		return map[string]any{}, nil
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(trimmed), &payload); err != nil {
		return nil, fmt.Errorf("Data source %s did not print valid JSON: %w", sourcePath, err)
	}
	if payload == nil {
		payload = map[string]any{}
	}
	return payload, nil
}

// RunDataSource executes a manifest dataSource and pipes stdout through daemon/internal/classic
// when a built-in transform is configured, or decodes JSON directly otherwise.
func RunDataSource(
	ctx context.Context,
	spec *DataSourceSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	opts DataSourceOptions,
) (map[string]any, error) {
	sourcePath, stdout, transform, err := RunDataSourceScript(ctx, spec, cmdCtx, bundleRoot, pm, opts)
	if err != nil {
		return nil, err
	}
	return DecodeDataSourceStdout(sourcePath, stdout, transform)
}

// EvaluatePrecheck evaluates an action's disk space precheck against the target filesystem.
func EvaluatePrecheck(
	ctx context.Context,
	precheck *PrecheckSpec,
	cmdCtx CommandContext,
	labels map[string]string,
	bundleRoot string,
) (*PrecheckEvaluation, error) {
	if precheck == nil || strings.TrimSpace(precheck.DiskSpaceGB) == "" {
		return nil, nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if cmdCtx.BundleRootPath == "" {
		cmdCtx.BundleRootPath = bundleRoot
	}
	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, nil)
	if err != nil {
		return nil, err
	}

	interpolated := Interpolate(precheck.DiskSpaceGB, resolvedCtx)
	requiredGB := EvaluateNumeric(interpolated)
	if math.IsNaN(requiredGB) || math.IsInf(requiredGB, 0) || requiredGB <= 0 {
		return nil, nil
	}

	pathExpr := precheck.DiskSpacePath
	if pathExpr == "" {
		pathExpr = "{{out_dir}}"
	}
	target := strings.TrimSpace(Interpolate(pathExpr, resolvedCtx))
	if target == "" {
		if cmdCtx.BundleRootPath != "" {
			target = cmdCtx.BundleRootPath
		} else if home, herr := os.UserHomeDir(); herr == nil {
			target = home
		}
	}
	expanded := ResolveUserPath(target, bundleRoot)
	availGB, ok := availableGBForPath(expanded)
	if !ok {
		return nil, nil
	}

	severity := "info"
	if availGB < requiredGB {
		severity = "warning"
	}
	requiredStr := FormatGB(requiredGB)
	availableStr := FormatGB(availGB)
	pathLabel := filepath.Base(expanded)
	if pathLabel == "" || pathLabel == "." {
		pathLabel = expanded
	}

	var title, formatStr string
	if severity == "warning" {
		title = labels["actionPrecheckDiskSpaceTitle"]
		if title == "" {
			title = "Not enough free disk space"
		}
		if precheck.WarningMessage != "" {
			formatStr = Interpolate(precheck.WarningMessage, resolvedCtx)
		} else {
			formatStr = labels["actionPrecheckDiskSpaceMessageFormat"]
			if formatStr == "" {
				formatStr = "Need %{required} GB free at %{path}, only %{available} GB available."
			}
		}
	} else {
		title = labels["actionPrecheckDiskSpaceInfoTitle"]
		if title == "" {
			title = "Disk space estimate"
		}
		formatStr = labels["actionPrecheckDiskSpaceInfoFormat"]
		if formatStr == "" {
			formatStr = "Estimated %{required} GB needed at %{path} (%{available} GB free)."
		}
	}

	msg := strings.ReplaceAll(formatStr, "%{required}", requiredStr)
	msg = strings.ReplaceAll(msg, "%{available}", availableStr)
	msg = strings.ReplaceAll(msg, "%{path}", pathLabel)

	return &PrecheckEvaluation{
		Severity:    severity,
		Title:       title,
		Message:     msg,
		RequiredGB:  requiredGB,
		AvailableGB: availGB,
		Path:        expanded,
		PathLabel:   pathLabel,
	}, nil
}

// EvaluateSetupInstallSizePrecheck evaluates manifest.setup.initialInstallSizeGB against bundleRoot.
func EvaluateSetupInstallSizePrecheck(
	ctx context.Context,
	manifest *BundleManifest,
	labels map[string]string,
	bundleRoot string,
) (*PrecheckEvaluation, error) {
	if manifest == nil || manifest.Setup == nil || manifest.Setup.InitialInstallSizeGB <= 0 {
		return nil, nil
	}
	return EvaluatePrecheck(
		ctx,
		&PrecheckSpec{
			DiskSpaceGB:   strconv.FormatFloat(manifest.Setup.InitialInstallSizeGB, 'f', -1, 64),
			DiskSpacePath: "{{bundleRoot}}",
		},
		CommandContext{BundleRootPath: bundleRoot},
		labels,
		bundleRoot,
	)
}

func availableGBForPath(target string) (float64, bool) {
	probe := target
	for probe != "" {
		bytesAvail, err := volumeAvailableBytes(probe)
		if err == nil {
			return float64(bytesAvail) / 1_073_741_824.0, true
		}
		parent := filepath.Dir(probe)
		if parent == probe {
			break
		}
		probe = parent
	}
	return 0, false
}
