package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	cliRuntimeProbeNegativeTTL = 30 * time.Second
)

var cliRuntimeProbeTimeout = 5 * time.Second

type cliRuntimeStatus struct {
	Error      error
	Ready      bool
	PythonPath string
	PixiAppDir string
}

func resolveExecutableFile(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	if strings.ContainsAny(trimmed, `/\`) {
		info, err := os.Stat(trimmed)
		if err != nil || info.IsDir() {
			return ""
		}
		abs, err := filepath.Abs(trimmed)
		if err != nil {
			return filepath.Clean(trimmed)
		}
		return filepath.Clean(abs)
	}
	found, err := exec.LookPath(trimmed)
	if err != nil {
		return ""
	}
	return filepath.Clean(found)
}

// pixiAppDirForPython returns the Pixi project root directory when pyPath is inside a
// Pixi environment (<appDir>/.pixi/envs/<env>/[bin/]python[.exe]) and the default
// environment's conda-meta/pixi marker file is present.
func pixiAppDirForPython(pyPath string) string {
	if pyPath == "" {
		return ""
	}
	prefix := filepath.Dir(pyPath)
	if strings.EqualFold(filepath.Base(prefix), "bin") {
		prefix = filepath.Dir(prefix)
	}
	envsDir := filepath.Dir(prefix)
	if !strings.EqualFold(filepath.Base(envsDir), "envs") {
		return ""
	}
	dotPixi := filepath.Dir(envsDir)
	if !strings.EqualFold(filepath.Base(dotPixi), ".pixi") {
		return ""
	}
	marker := filepath.Join(envsDir, "default", "conda-meta", "pixi")
	info, err := os.Stat(marker)
	if err != nil || info.IsDir() {
		return ""
	}
	return filepath.Dir(dotPixi)
}

func hasSiblingWgsextractCLI(pyPath string) bool {
	if pyPath == "" {
		return false
	}
	dir := filepath.Dir(pyPath)
	candidates := []string{
		filepath.Join(dir, "wgsextract"),
		filepath.Join(dir, "wgsextract.exe"),
		filepath.Join(dir, "Scripts", "wgsextract.exe"),
	}
	for _, candidate := range candidates {
		if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
			return true
		}
	}
	return false
}

func isWgsextractWrapperPath(scriptPath string) bool {
	base := strings.ToLower(filepath.Base(strings.ReplaceAll(strings.TrimSpace(scriptPath), "\\", "/")))
	return base == "run-wgsextract.sh" || base == "run-wgsextract.ps1"
}

func (s *Server) isOnlineOnlyPath(ctx context.Context, target string) bool {
	if strings.TrimSpace(target) == "" {
		return false
	}
	if ctx == nil {
		ctx = context.Background()
	}
	check := s.cfg.IsOnlineOnlyPath
	if check == nil {
		check = dataless.IsOnlineOnlyPath
	}
	offline, err := check(ctx, target)
	return err != nil || offline
}

func (s *Server) invalidateCLIRuntimeProbeCache() {
	s.cliRuntimeProbeMu.Lock()
	s.cliRuntimeProbeGeneration++
	s.cliRuntimeProbePath = ""
	s.cliRuntimeProbeOK = false
	s.cliRuntimeProbeDone = false
	s.cliRuntimeProbeAt = time.Time{}
	s.cliRuntimeProbeMu.Unlock()
}

func (s *Server) probePythonImportsWgsextract(ctx context.Context, pyPath string) bool {
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil || s.isOnlineOnlyPath(ctx, pyPath) {
		return false
	}

	s.cliRuntimeProbeMu.Lock()
	if s.cliRuntimeProbeDone && s.cliRuntimeProbePath == pyPath {
		if s.cliRuntimeProbeOK {
			s.cliRuntimeProbeMu.Unlock()
			return true
		}
		if time.Since(s.cliRuntimeProbeAt) < cliRuntimeProbeNegativeTTL {
			s.cliRuntimeProbeMu.Unlock()
			return false
		}
	}
	generation := s.cliRuntimeProbeGeneration
	s.cliRuntimeProbeMu.Unlock()

	probeCtx, cancel := context.WithTimeout(ctx, cliRuntimeProbeTimeout)
	defer cancel()

	res, startErr := jobs.RunHardenedPython(probeCtx, jobs.PythonRunOptions{
		Executable: pyPath,
		Args:       []string{"-c", "import wgsextract_cli"},
	})
	var runErr error
	if startErr != nil {
		runErr = startErr
	} else if res != nil {
		if res.WaitErr != nil {
			runErr = res.WaitErr
		} else if res.TerminateErr != nil {
			runErr = res.TerminateErr
		}
	}

	// Never cache client cancellation or probe timeout as either a positive or
	// negative result (a timed-out probe that traps SIGTERM and exits 0 must not
	// be cached as healthy).
	if ctx.Err() != nil || probeCtx.Err() != nil ||
		errors.Is(runErr, context.Canceled) || errors.Is(runErr, context.DeadlineExceeded) {
		return false
	}

	s.cliRuntimeProbeMu.Lock()
	defer s.cliRuntimeProbeMu.Unlock()
	if generation != s.cliRuntimeProbeGeneration {
		return runErr == nil
	}
	s.cliRuntimeProbePath = pyPath
	s.cliRuntimeProbeOK = runErr == nil
	s.cliRuntimeProbeDone = true
	s.cliRuntimeProbeAt = time.Now()
	return runErr == nil
}

// detectWorkingCLIRuntime reports whether wgsextractd has a working configured --python
// or installed desktop CLI runtime available for Classic setup status and data sources.
func (s *Server) detectWorkingCLIRuntime(ctx context.Context) cliRuntimeStatus {
	if configured := strings.TrimSpace(s.cfg.PythonExecutable); configured != "" {
		pyPath := resolveExecutableFile(configured)
		if pyPath == "" || s.isOnlineOnlyPath(ctx, pyPath) {
			return cliRuntimeStatus{}
		}
		if appDir := pixiAppDirForPython(pyPath); appDir != "" {
			return cliRuntimeStatus{Ready: true, PythonPath: pyPath, PixiAppDir: appDir}
		}
		if hasSiblingWgsextractCLI(pyPath) || s.probePythonImportsWgsextract(ctx, pyPath) {
			return cliRuntimeStatus{Ready: true, PythonPath: pyPath}
		}
		return cliRuntimeStatus{}
	}
	if strings.TrimSpace(s.cfg.AppSupportDir) != "" || strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")) != "" {
		pyPath, _, err := jobs.ResolveInstalledRuntimePython(s.cfg.AppSupportDir)
		if err != nil {
			return cliRuntimeStatus{Error: err}
		}
		if pyPath != "" {
			if s.isOnlineOnlyPath(ctx, pyPath) {
				return cliRuntimeStatus{}
			}
			return cliRuntimeStatus{
				Ready:      true,
				PythonPath: pyPath,
				PixiAppDir: pixiAppDirForPython(pyPath),
			}
		}
	}
	return cliRuntimeStatus{}
}

// requireCurrentCLI protects bundled download commands not present in older CLIs.
// Read-only operations keep using the installed runtime until Setup completes.
func (s *Server) requireCurrentCLI(ctx context.Context, snap bundleSnapshot) *auth.HTTPError {
	if s.cliRuntimeReadyForManifest(ctx, snap.manifest, snap.bundleRoot) {
		return nil
	}
	return &auth.HTTPError{Status: http.StatusServiceUnavailable, Code: "setup_required", Message: "The analysis tools need an update. Run Setup to finish updating WGS Extract."}
}

func (s *Server) cliRuntimeErrorForManifest(ctx context.Context, manifest *runner.BundleManifest) error {
	if manifest == nil || (manifest.ID != "" && manifest.ID != "wgs-extract") {
		return nil
	}
	return s.detectWorkingCLIRuntime(ctx).Error
}

func (s *Server) cliRuntimeReadyForManifest(ctx context.Context, manifest *runner.BundleManifest, bundleRoot string) bool {
	if manifest == nil {
		return false
	}
	if manifest.ID != "" && manifest.ID != "wgs-extract" {
		return false
	}
	if !s.detectWorkingCLIRuntime(ctx).Ready {
		return false
	}
	if strings.TrimSpace(s.cfg.PythonExecutable) == "" &&
		runner.HasStaleSetupToolsWithOptions(ctx, manifest, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir, s.cfg.IsOnlineOnlyPath) {
		return false
	}
	return true
}

var (
	errStaleSetupRunChanged   = errors.New("persisted setupRun changed concurrently")
	errStaleSetupRunCancelled = errors.New("stale setupRun check cancelled")
)

func samePersistedSetupRun(observed, persisted map[string]any) bool {
	if observed == nil || persisted == nil {
		return false
	}
	return reflect.DeepEqual(observed, persisted)
}

// forgetStaleSetupRun clears a previously completed setupRun when an installed
// desktop runtime tool is missing or no longer matches the bundle's pinned version.
// Clearing is verified under the settings-file lock so a newer concurrent setup result
// is never overwritten, and aborted cleanly if ctx is cancelled. When stale clearing
// is confirmed but disk persistence fails for an unrelated I/O error, the stale setupRun
// is still suppressed in the returned in-memory response.
func (s *Server) forgetStaleSetupRun(ctx context.Context, manifest *runner.BundleManifest, bundleRoot string, bundleState map[string]any) {
	if bundleState == nil || strings.TrimSpace(s.cfg.PythonExecutable) != "" {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if ctx.Err() != nil {
		return
	}
	sr, ok := bundleState["setupRun"].(map[string]any)
	if !ok || sr == nil {
		return
	}
	status, _ := sr["status"].(string)
	if status != "ok" && status != "warning" {
		return
	}
	// Activation repair is a derived status, not a change to the user's saved
	// Setup result. Re-reading after a successful capture clears it automatically.
	if s.cliRuntimeErrorForManifest(ctx, manifest) != nil {
		bundleState["setupRun"] = nil
		return
	}
	if !runner.HasStaleSetupToolsWithOptions(ctx, manifest, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir, s.cfg.IsOnlineOnlyPath) {
		return
	}
	if ctx.Err() != nil {
		return
	}
	if bundleRoot == "" {
		bundleState["setupRun"] = nil
		return
	}

	observed := sr
	var latestSetupRun any
	updated, err := s.saveBundleStatePatchIf(bundleRoot, map[string]any{"setupRun": nil}, nil, func(current map[string]any) error {
		if ctx.Err() != nil {
			return errStaleSetupRunCancelled
		}
		latestSetupRun = current["setupRun"]
		persisted, ok := latestSetupRun.(map[string]any)
		if !ok || !samePersistedSetupRun(observed, persisted) {
			return errStaleSetupRunChanged
		}
		if !runner.HasStaleSetupToolsWithOptions(ctx, manifest, bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir, s.cfg.IsOnlineOnlyPath) {
			if ctx.Err() != nil {
				return errStaleSetupRunCancelled
			}
			return errStaleSetupRunChanged
		}
		if ctx.Err() != nil {
			return errStaleSetupRunCancelled
		}
		return nil
	})
	if err != nil {
		if errors.Is(err, errStaleSetupRunChanged) {
			bundleState["setupRun"] = latestSetupRun
			return
		}
		if errors.Is(err, errStaleSetupRunCancelled) || ctx.Err() != nil {
			return
		}
		log.Printf("wgsextractd: could not clear stale setupRun for %s: %v", bundleRoot, err)
		bundleState["setupRun"] = nil
		return
	}
	if updated != nil {
		bundleState["setupRun"] = updated["setupRun"]
	} else {
		bundleState["setupRun"] = nil
	}
}

func (s *Server) classicCLIExtraEnv(ctx context.Context, base map[string]string) map[string]string {
	var out map[string]string
	if len(base) > 0 {
		out = make(map[string]string, len(base)+1)
		for k, v := range base {
			out[k] = v
		}
	}
	if strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")) != "" {
		return out
	}
	rt := s.detectWorkingCLIRuntime(ctx)
	if rt.Ready && rt.PixiAppDir != "" {
		if out == nil {
			out = make(map[string]string, 1)
		}
		out["WGSEXTRACT_APP_DIR"] = rt.PixiAppDir
	}
	return out
}

func (s *Server) runDataSourceWithConfiguredPython(
	ctx context.Context,
	spec *runner.DataSourceSpec,
	cmdCtx runner.CommandContext,
	bundleRoot string,
	manifest *runner.BundleManifest,
) (map[string]any, bool, error) {
	stdout, handled, err := s.runDataSourceScriptWithConfiguredPython(ctx, spec, cmdCtx, bundleRoot, manifest)
	if !handled || err != nil {
		return nil, handled, err
	}
	payload, derr := runner.DecodeDataSourceStdout(spec.Path, stdout, spec.Transform)
	return payload, true, derr
}

// classicDataSourceConfigPath resolves the --config argument against the
// command's working directory, not the daemon's. The tools cache stamps it too.
func (s *Server) classicDataSourceConfigPath(bundleRoot, workingDir, wsDir string) (string, error) {
	configPath := strings.TrimSpace(os.Getenv("WGSEXTRACT_GUI_CONFIG_PATH"))
	if configPath == "" {
		configPath = s.activeConfigFilePath()
	}
	if configPath == "" {
		if wsDir != "" {
			configPath = filepath.Join(wsDir, "config.toml")
		} else {
			configPath = filepath.Join(bundleRoot, "config.toml")
		}
	}

	if configPath == "~" || strings.HasPrefix(configPath, "~/") || (runtime.GOOS == "windows" && strings.HasPrefix(configPath, `~\`)) {
		if home, herr := os.UserHomeDir(); herr == nil && home != "" {
			if configPath == "~" {
				configPath = home
			} else {
				configPath = filepath.Join(home, configPath[2:])
			}
		}
	}
	if !filepath.IsAbs(configPath) {
		configPath = filepath.Join(workingDir, configPath)
	}
	return filepath.Abs(configPath)
}

// runDataSourceScriptWithConfiguredPython runs a wrapper data source with the configured
// Python instead of the bundle's runtime and returns its stdout; handled is false when it doesn't apply.
func (s *Server) runDataSourceScriptWithConfiguredPython(
	ctx context.Context,
	spec *runner.DataSourceSpec,
	cmdCtx runner.CommandContext,
	bundleRoot string,
	manifest *runner.BundleManifest,
) (string, bool, error) {
	if spec == nil || !isWgsextractWrapperPath(spec.Path) || strings.TrimSpace(s.cfg.PythonExecutable) == "" {
		return "", false, nil
	}
	if pyPath := resolveExecutableFile(s.cfg.PythonExecutable); pyPath != "" {
		if err := runner.CheckOnlineOnlyPath(ctx, pyPath, bundleRoot, s.cfg.IsOnlineOnlyPath); err != nil {
			return "", true, err
		}
	}
	rt := s.detectWorkingCLIRuntime(ctx)
	if !rt.Ready || rt.PythonPath == "" {
		return "", false, nil
	}
	if err := runner.ValidateDataSourceSpec(spec); err != nil {
		return "", true, err
	}
	workingDir := bundleRoot
	if spec.WorkingDirectory != "" {
		var err error
		workingDir, err = runner.ResolveBundlePath(spec.WorkingDirectory, bundleRoot)
		if err != nil {
			return "", true, err
		}
	}
	if cmdCtx.BundleRootPath == "" {
		cmdCtx.BundleRootPath = bundleRoot
	}
	resolvedCtx, err := runner.ContextWithFileState(ctx, cmdCtx, bundleRoot, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		return "", true, err
	}
	dsCmd := runner.CommandSpec{
		Executable:        spec.Path,
		Arguments:         spec.Arguments,
		OptionalArguments: spec.OptionalArguments,
	}
	if err := runner.ValidateRenderedArguments(manifest, dsCmd, resolvedCtx); err != nil {
		return "", true, err
	}
	rendered := runner.RenderedCommand(dsCmd, resolvedCtx)

	wsDir := s.activeWorkspaceDir()
	absWorkingDir, err := filepath.Abs(workingDir)
	if err != nil {
		return "", true, err
	}
	configPath, err := s.classicDataSourceConfigPath(bundleRoot, absWorkingDir, wsDir)
	if err != nil {
		return "", true, err
	}

	pyArgs := make([]string, 0, len(rendered.Arguments)+4)
	pyArgs = append(pyArgs, "-m", "wgsextract_cli", "--config", configPath)
	pyArgs = append(pyArgs, rendered.Arguments...)

	// Admit the FINAL invocation, including both the resolved Python interpreter
	// and the exact resolved --config path.
	if err := runner.CheckOnlineOnlyPath(ctx, configPath, absWorkingDir, s.cfg.IsOnlineOnlyPath); err != nil {
		return "", true, err
	}
	if err := runner.CheckCommandInputsOnlineOnly(ctx, &dsCmd, resolvedCtx, rt.PythonPath, pyArgs, bundleRoot, s.cfg.IsOnlineOnlyPath); err != nil {
		return "", true, err
	}

	envOverrides := runner.BundleEnvironment(bundleRoot, wsDir, s.cfg.AppSupportDir)
	envOverrides["WGSEXTRACT_GUI_DATA_SOURCE"] = "1"
	for k, v := range cmdCtx.FieldValues {
		if v != nil {
			envOverrides["WGSEXTRACT_GUI_FIELD_"+runner.EnvironmentKey(k)] = fmt.Sprint(v)
		}
	}
	for k, v := range cmdCtx.ConfigValues {
		if v != nil {
			envOverrides["WGSEXTRACT_GUI_CONFIG_"+runner.EnvironmentKey(k)] = fmt.Sprint(v)
		}
	}
	for k, v := range spec.Environment {
		envOverrides[k] = runner.Interpolate(v, resolvedCtx)
	}

	timeout := runner.DefaultDataSourceTimeout()
	if spec.TimeoutSeconds > 0 {
		timeout = time.Duration(spec.TimeoutSeconds * float64(time.Second))
	}

	baseEnv := jobs.PythonBridgeEnv(os.Environ(), rt.PythonPath)
	res, err := s.pm.Run(ctx, rt.PythonPath, pyArgs, runner.RunOptions{
		Cwd:            workingDir,
		Env:            runner.MergeEnvironment(baseEnv, envOverrides),
		Timeout:        timeout,
		MaxOutputBytes: classic.MaxTransformInputBytes,
	})
	if err != nil {
		return "", true, err
	}
	if res.ExitCode == nil || *res.ExitCode != 0 {
		return "", true, runner.NewDataSourceProcessError(spec.Path, res.ExitCode, res.Stderr)
	}
	if res.StdoutTruncated {
		return "", true, fmt.Errorf("Data source %s stdout was truncated.", spec.Path)
	}
	return res.Stdout, true, nil
}

var nextSetupToolNameRe = regexp.MustCompile(`^[A-Za-z0-9][\w.-]{0,47}$`)

// WorkspaceMoveTarget describes a workspace relocation request for POST /api/workspace-location/move.
type WorkspaceMoveTarget struct {
	Folder    string         `json:"folder,omitempty"`
	ControlID string         `json:"controlID,omitempty"`
	Key       string         `json:"key,omitempty"`
	Expected  map[string]any `json:"expected,omitempty"`
}

// checkDownloadPolicy implements the single fail-closed download consent & network-mode gate
// for automatic setup, manual setup, bootstrap-reference-library, and optional tool installs.
// Pending first-launch consent ALWAYS denies downloads, and unknown network cost maps to "low".
func (s *Server) checkDownloadPolicy(automatic, allowLargeDownload, isToolInstall bool) *auth.HTTPError {
	st := s.readNetworkSettingsState()
	if st.Consent == "pending" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Choose your network preferences before running downloads.",
			Code:    "network_forbidden",
		}
	}
	if st.EffectiveMode == "off" {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Downloads are not allowed by the Network mode setting.",
			Code:    "network_forbidden",
		}
	}
	if automatic {
		if st.Consent != "accepted" || st.EffectiveMode != "full" {
			return &auth.HTTPError{
				Status:  http.StatusForbidden,
				Message: "Automatic setup downloads are not allowed by the Network mode setting.",
				Code:    "network_forbidden",
			}
		}
		return nil
	}
	if isToolInstall {
		if !allowLargeDownload {
			return &auth.HTTPError{
				Status:  http.StatusForbidden,
				Message: "Tool downloads require confirmation and a Network mode other than Off.",
				Code:    "network_forbidden",
			}
		}
		return nil
	}
	// Manual setup / bootstrap: low mode (including automatic with unknown/constrained cost)
	// requires explicit allowLargeDownload confirmation.
	if st.EffectiveMode == "low" && !allowLargeDownload {
		return &auth.HTTPError{
			Status:  http.StatusForbidden,
			Message: "Setup downloads are not allowed by the Network mode setting without confirmation.",
			Code:    "network_forbidden",
		}
	}
	return nil
}

func (s *Server) handleSetupStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	s.handleStepStream(w, r, info, true)
}

func (s *Server) handleUninstallStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	s.handleStepStream(w, r, info, false)
}

func (s *Server) handleStepStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo, isSetup bool) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	var body struct {
		SetupRevision      *int64 `json:"setupRevision"`
		Automatic          bool   `json:"automatic"`
		AllowLargeDownload bool   `json:"allowLargeDownload"`
		PersistResult      bool   `json:"persistResult"`
		Locale             string `json:"locale"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	assertSetupRevision := func() *auth.HTTPError {
		if !isSetup {
			return nil
		}
		s.bundleMu.RLock()
		curRev := s.setupRevision
		changing := s.setupContextChanging
		s.bundleMu.RUnlock()
		if changing || (body.SetupRevision != nil && *body.SetupRevision != curRev) {
			return &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}
		}
		return nil
	}

	if herr := assertSetupRevision(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}

	confirmedLargeDownload := isSetup && !body.Automatic && body.AllowLargeDownload
	checkSetupNetwork := func() *auth.HTTPError {
		if !isSetup {
			return nil
		}
		if herr := assertSetupRevision(); herr != nil {
			return herr
		}
		return s.checkDownloadPolicy(body.Automatic, confirmedLargeDownload, false)
	}

	if herr := checkSetupNetwork(); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	// Running manual setup after "Not now" (deferred) answers the first-launch question while keeping update checks as set.
	if isSetup && !body.Automatic {
		s.acceptNetworkConsentForSetup()
	}

	runCtx, runCancel := context.WithCancel(r.Context())
	defer runCancel()
	releaseAdmit, herr := s.admitBundleRun(snap.generation, "", nil, runCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(runCtx)
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	var installStepID string
	installedCLI := false
	runOpts := runner.SetupRunOptions{
		UsersWorkspace: s.activeWorkspaceDir(),
		AppDataDir:     s.cfg.AppSupportDir,
		Locker:         s.setupLocker,
		TransformArgs: func(executable string, args []string) ([]string, error) {
			if herr := checkSetupNetwork(); herr != nil {
				return nil, herr
			}
			if isSetup && isBootstrapLibraryCmd(executable, args) {
				// Setup may install a candidate SHA or use Pixi without a saved
				// activation. Its successful install is sufficient for later steps.
				if !installedCLI {
					if herr := s.requireCurrentCLI(runCtx, snap); herr != nil {
						return nil, herr
					}
				}
				if confirmedLargeDownload {
					return append(append([]string(nil), args...), "--allow-large-download"), nil
				}
			}
			return args, nil
		},
	}

	var (
		summary runner.SetupSummary
		err     error
	)
	invalidateTools := sync.OnceFunc(s.invalidateToolsCache)
	invalidateRuntime := sync.OnceFunc(s.invalidateCLIRuntimeProbeCache)
	defer func() {
		invalidateRuntime()
		invalidateTools()
		s.invalidateReferencesCache()
	}()
	emitStepEvent := func(ev runner.SetupEvent) {
		if isSetup && ev.Type == "step-start" && ev.Step != nil &&
			isSetupScriptCmd(ev.Step.Executable, ev.Step.Arguments, "setup-wgsextract-pixi") {
			installStepID = ev.Step.ID
		}
		if isSetup && ev.Type == "step-complete" && ev.StepResult != nil &&
			installStepID != "" && ev.StepResult.ID == installStepID {
			installedCLI = ev.StepResult.Status == "ok"
		}
		// The terminal event follows persistence and post-install recovery.
		if ev.Type == "complete" {
			return
		}
		s.setupEventLog.append(ev)
		_ = sw.Emit(ev)
	}
	if isSetup {
		summary, err = runner.RunSetup(runCtx, snap.manifest, snap.bundleRoot, s.pm, emitStepEvent, runOpts)
	} else {
		summary, err = runner.RunUninstall(runCtx, snap.manifest, snap.bundleRoot, s.pm, emitStepEvent, runOpts)
	}

	if err != nil {
		errEvent := map[string]any{
			"type": "complete",
			"result": map[string]any{
				"status":  "failed",
				"results": []any{},
				"error":   err.Error(),
			},
		}
		s.setupEventLog.append(errEvent)
		invalidateTools()
		invalidateRuntime()
		_ = sw.EmitTerminal(errEvent)
		return
	}

	var persistenceErr error
	if isSetup && body.PersistResult && runCtx.Err() == nil {
		if herr := assertSetupRevision(); herr != nil {
			persistenceErr = herr
		} else {
			compact := make([]map[string]any, 0, len(summary.Results))
			for _, res := range summary.Results {
				compact = append(compact, map[string]any{
					"id":         res.ID,
					"label":      res.Label,
					"status":     res.Status,
					"exitCode":   res.ExitCode,
					"durationMs": res.DurationMs,
				})
			}
			setupRunPatch := map[string]any{
				"status":      summary.Status,
				"results":     compact,
				"completedAt": time.Now().UTC().Format(time.RFC3339Nano),
			}
			if summary.Error != "" {
				setupRunPatch["error"] = summary.Error
			}
			_, persistenceErr = s.saveBundleStatePatch(snap.bundleRoot, map[string]any{
				"setupRun": setupRunPatch,
			}, func() error {
				if herr := assertSetupRevision(); herr != nil {
					return herr
				}
				return nil
			})
		}
	}

	// Fresh-install recovery: if Setup succeeded and a managed job server is configured
	// (including one that failed initial startup before Setup installed the runtime),
	// start or retry it now and install its ready address into the proxy workspace.
	if isSetup && summary.Status == "ok" && runCtx.Err() == nil {
		if jm := s.currentJobManager(); jm != nil && jm.ActiveAddress() == nil {
			startCtx, cancel := context.WithTimeout(s.serverCtx, 30*time.Second)
			_, _ = s.ensureManagedJobServerForGen(startCtx, snap.generation)
			cancel()
		}
	}
	result := struct {
		runner.SetupSummary
		PersistenceError string `json:"persistenceError,omitempty"`
	}{SetupSummary: summary}
	if persistenceErr != nil {
		result.PersistenceError = persistenceErr.Error()
	}
	terminal := map[string]any{"type": "complete", "result": result}
	s.setupEventLog.append(terminal)
	invalidateTools()
	invalidateRuntime()
	_ = sw.EmitTerminal(terminal)
}

func isBootstrapLibraryCmd(executable string, args []string) bool {
	return isSetupScriptCmd(executable, args, "bootstrap-reference-library")
}

func isSetupScriptCmd(executable string, args []string, name string) bool {
	check := func(s string) bool {
		base := strings.ToLower(filepath.Base(strings.ReplaceAll(s, `\`, "/")))
		return base == name+".sh" || base == name+".ps1"
	}
	if check(executable) {
		return true
	}
	for _, a := range args {
		if check(a) {
			return true
		}
	}
	return false
}

func (s *Server) handleSetupReportProblem(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Title   string `json:"title"`
		Details string `json:"details"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.Setup == nil || snap.manifest.Setup.ProblemReport == nil || strings.TrimSpace(snap.manifest.Setup.ProblemReport.URL) == "" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "This app has no place to report setup problems.", Code: "not_found"}, false)
		return
	}
	builtURL, err := policy.Default().AuthorizeAndBuildSetupProblemReportURL(
		s.policyNetworkSettings(),
		policy.SetupProblemReportSpec{
			URL:   snap.manifest.Setup.ProblemReport.URL,
			Field: snap.manifest.Setup.ProblemReport.Field,
		},
		policy.SetupProblem{
			Title:   strings.TrimSpace(body.Title),
			Details: strings.TrimSpace(body.Details),
		},
		policy.DefaultSetupProblemReportEnvironment(s.cfg.AppVersion, snap.manifest.Version),
	)
	if err != nil {
		if errors.Is(err, policy.ErrNetworkActivityDenied) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This operation is not allowed by the Network mode setting.", Code: "network_disallowed"}, false)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Invalid problem report URL.", Code: "not_found"}, false)
		return
	}

	// Open via detached opener strictly OUTSIDE ProcessManager kill list.
	if err := opener.OpenURL(r.Context(), builtURL.String(), s.openerOptions()); err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not open problem report URL."}, false)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleNextSetup(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		MetadataOnly bool `json:"metadataOnly"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.ID != "" && snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	var rawSteps []runner.SetupStep
	if snap.manifest.Setup != nil {
		rawSteps = runner.SetupStepsForPlatform(snap.manifest.Setup.Steps, "")
	}
	steps := make([]map[string]any, 0, len(rawSteps))
	for _, st := range rawSteps {
		steps = append(steps, map[string]any{
			"id":    st.ID,
			"label": st.Label,
		})
	}
	state := s.readBundleState(snap.bundleRoot)
	running := s.setupLocker.Running(snap.bundleRoot)
	if !running {
		s.forgetStaleSetupRun(r.Context(), snap.manifest, snap.bundleRoot, state)
	}
	var lastRun any
	var lastRunError string
	if sr, ok := state["setupRun"].(map[string]any); ok && sr != nil {
		lastRun = sr["status"]
		if errText, ok := sr["error"].(string); ok {
			lastRunError = strings.TrimSpace(errText)
		}
	}
	managed := strings.TrimSpace(s.cfg.PythonExecutable) == "" && strings.TrimSpace(s.cfg.AppSupportDir) != ""
	resp := map[string]any{
		"revision":          snap.setupRevision,
		"steps":             steps,
		"running":           running,
		"cliRuntimeManaged": managed,
	}
	// Managed readiness reads activation/version files and filesystem metadata.
	// A chosen Python may need an import probe; never launch it for the notice.
	if !body.MetadataOnly || managed {
		resp["cliRuntimeReady"] = s.cliRuntimeReadyForManifest(r.Context(), snap.manifest, snap.bundleRoot)
		if err := s.cliRuntimeErrorForManifest(r.Context(), snap.manifest); err != nil {
			resp["cliRuntimeError"] = err.Error()
			resp["cliRuntimeErrorCode"] = jobsErrToHTTPError(err).Code
		}
	}
	if lastRun != nil {
		resp["lastRun"] = lastRun
	}
	if lastRun == "failed" && lastRunError != "" {
		resp["lastRunError"] = lastRunError
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleNextSetupToolStream(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var body struct {
		Tool          string `json:"tool"`
		Action        string `json:"action"`
		SetupRevision *int64 `json:"setupRevision"`
		AllowDownload bool   `json:"allowDownload"`
		AcceptLicense bool   `json:"acceptLicense"`
		LicenseURL    string `json:"licenseURL"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	install := body.Action == "install"
	if !nextSetupToolNameRe.MatchString(body.Tool) || (!install && body.Action != "remove") {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid optional tool action.", Code: "usage"}, false)
		return
	}

	snap, herr := s.snapshotBundleForRequest(r.Context(), r)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if snap.manifest.ID != "" && snap.manifest.ID != "wgs-extract" {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: "Not found.", Code: "not_found"}, false)
		return
	}

	if body.SetupRevision != nil && *body.SetupRevision != snap.setupRevision {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "setupBundleChanged", Code: "setupBundleChanged"}, false)
		return
	}

	// Single fail-closed download consent & network-mode check before probing.
	if install {
		if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
	}

	// Probe tool inventory to confirm eligibility and license requirement.
	rawInv, err := s.cachedNextTools(r.Context(), true, false)
	if err != nil {
		writeHTTPError(w, err, false)
		return
	}

	var parsedInv toolInventorySummary
	_ = json.Unmarshal(rawInv, &parsedInv)
	var matchedTool *toolEligibilityEntry
	if parsedInv.Status == "ok" {
		for i := range parsedInv.Tools {
			item := &parsedInv.Tools[i]
			if item.Name == body.Tool && item.Group == "optional" {
				matchedTool = item
				break
			}
		}
	}
	if matchedTool == nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This tool action is no longer available. Check installed tools again.", Code: "conflict"}, false)
		return
	}
	canAct := matchedTool.CanUninstall
	if install {
		canAct = matchedTool.CanInstall
	}
	if !canAct {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "This tool action is no longer available. Check installed tools again.", Code: "conflict"}, false)
		return
	}
	licenseReq := matchedTool.LicenseAcceptanceRequired
	if install && licenseReq {
		licURL := ""
		if matchedTool.License != nil {
			licURL = matchedTool.License.URL
		}
		if !body.AcceptLicense || licURL == "" || body.LicenseURL != licURL {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Review and accept the current tool license before installing.", Code: "license_required"}, false)
			return
		}
	}

	actionID := "tool-uninstall"
	if install {
		if licenseReq {
			actionID = "tool-install-licensed"
		} else {
			actionID = "tool-install"
		}
	}
	action, err := runner.ResolveActionReference(snap.manifest, runner.ActionReference{
		PageID:    "tools",
		SectionID: "tool-management",
		ControlID: "tools",
		ActionID:  actionID,
	}, nil)
	if err != nil {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusNotFound, Message: err.Error(), Code: "not_found"}, false)
		return
	}

	// Re-check fail-closed download policy right at dispatch after async tool probe.
	if install {
		if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
			writeHTTPError(w, herr, false)
			return
		}
	}

	runCtx, runCancel := context.WithCancel(r.Context())
	defer runCancel()
	releaseAdmit, herr := s.admitBundleRun(snap.generation, "", nil, runCancel)
	if herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	defer releaseAdmit()

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(runCtx)
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	defer s.invalidateToolsCache()
	runErr := s.setupLocker.WithLock(snap.bundleRoot, func() error {
		if install {
			if herr := s.checkDownloadPolicy(false, body.AllowDownload, true); herr != nil {
				return herr
			}
		}
		_, err := runner.RunAction(runCtx, action, runner.CommandContext{
			BundleRootPath:     snap.bundleRoot,
			UsersWorkspacePath: s.activeWorkspaceDir(),
			RowValues:          map[string]any{"tool": body.Tool},
		}, snap.bundleRoot, s.pm, func(ev runner.ActionEvent) {
			if ev.Type == "complete" {
				_ = sw.EmitTerminal(ev)
				return
			}
			_ = sw.Emit(ev)
		}, runner.ActionOptions{
			Manifest:         snap.manifest,
			UsersWorkspace:   s.activeWorkspaceDir(),
			AppDataDir:       s.cfg.AppSupportDir,
			ExtraEnv:         s.classicCLIExtraEnv(runCtx, nil),
			IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
		})
		return err
	})
	if runErr != nil {
		_ = sw.EmitTerminal(map[string]any{"type": "error", "error": runErr.Error()})
	}
}

func (s *Server) handleNextSetupJobServer(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}
	var ignored map[string]any
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &ignored); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	logEntries := []string{}
	if jm := s.currentJobManager(); jm != nil {
		logEntries = jm.StartupLog()
	}
	writeJSON(w, http.StatusOK, map[string]any{"log": logEntries})
}

func (s *Server) handleWorkspaceMove(w http.ResponseWriter, r *http.Request, info requestAuthInfo) {
	if !s.requireDesktopRoute(w, r, info) {
		return
	}

	var body struct {
		Folder    string         `json:"folder"`
		ControlID string         `json:"controlID"`
		Key       string         `json:"key"`
		Expected  map[string]any `json:"expected"`
	}
	if herr := decodeJSONBody(r, s.cfg.MaxBodyBytes, &body); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	hasCtrl := body.ControlID != ""
	hasKey := body.Key != ""
	if hasCtrl != hasKey || (body.Expected != nil && (!hasCtrl || !hasKey)) {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid workspace move target.", Code: "usage"}, false)
		return
	}

	// Serialize workspace relocation with bundle transitions (lock order: bundleTransitionMu ->
	// workspaceMoveMu -> bundleMu) BEFORE starting the stream so stale revision/generation checks
	// are evaluated atomically and no bundle load can overlap a workspace move or reject its
	// post-move state.json rewrite.
	s.bundleTransitionMu.Lock()
	defer s.bundleTransitionMu.Unlock()
	s.workspaceMoveMu.Lock()
	defer s.workspaceMoveMu.Unlock()

	s.bundleMu.RLock()
	transitioning := s.setupContextChanging
	s.bundleMu.RUnlock()
	if transitioning {
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusPreconditionFailed, Message: "bundleStateStale", Code: "stale_bundle_generation"}, false)
		return
	}

	if herr := s.assertCurrentBundleGenerationHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if herr := s.assertCurrentWorkspaceRevisionHeader(r); herr != nil {
		writeHTTPError(w, herr, false)
		return
	}
	if s.mcpHandler != nil {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_move_unsupported",
			Message: "Workspace moves are not available while MCP mode is active.",
		}, false)
		return
	}
	owner := s.acquireRequestWorkspace(w, false)
	if owner == nil {
		return
	}
	defer owner.Release()
	prevWS := owner.mustSnapshot()
	if prevWS.nativeJobs != nil && prevWS.nativeJobs.HasActiveJobs() {
		writeHTTPError(w, &auth.HTTPError{
			Status:  http.StatusConflict,
			Code:    "workspace_move_busy",
			Message: "Wait for running or queued jobs to finish before moving the workspace.",
		}, false)
		return
	}

	var snap bundleSnapshot
	if s.cfg.WorkspaceMoveFunc == nil {
		var herr *auth.HTTPError
		snap, herr = s.snapshotBundleForRequest(r.Context(), r)
		if herr != nil {
			// Still allow moving workspace even when no manifest is loaded if workspaceDir is set.
			if s.activeWorkspaceDir() == "" {
				writeHTTPError(w, herr, false)
				return
			}
			snap.bundleRoot = s.activeBundleRoot()
		}
	}

	target := WorkspaceMoveTarget{
		Folder:    strings.TrimSpace(body.Folder),
		ControlID: body.ControlID,
		Key:       body.Key,
		Expected:  body.Expected,
	}

	sw := newEventStreamWriterWithTimeout(w, r, s.cfg.StreamWriteTimeout)
	sw.Start()
	unbindCancel := sw.BindCancel(r.Context())
	defer func() {
		unbindCancel()
		sw.Close()
	}()

	oldWS := s.activeWorkspaceDir()
	// Snapshot native service options and stop idle nativeJobs BEFORE moving files
	// so owner.guard and open handles never block directory relocation.
	var (
		hadNativeJobs   bool
		origJobsOpts    jobs.ManagerOptions
		hadNativeLib    bool
		rebindLibOnMove bool
		origLibOpts     library.Options
	)
	if prevWS.nativeJobs != nil {
		hadNativeJobs = true
		origJobsOpts = prevWS.nativeJobs.RelocateOptions("", "")
	}
	if prevWS.nativeLibrary != nil {
		hadNativeLib = true
		rebindLibOnMove = s.cfg.WorkspaceMoveFunc == nil
		origLibOpts = prevWS.nativeLibrary.RelocateOptions("", "")
	}
	rebindNative := func(fromRoot, toRoot string) error {
		relocating := fromRoot != "" && toRoot != ""
		restoreLib := hadNativeLib && (!relocating || rebindLibOnMove)
		if !hadNativeJobs && !restoreLib {
			return nil
		}
		var newLib *library.Service
		if restoreLib {
			lopts := origLibOpts
			if relocating {
				lopts = prevWS.nativeLibrary.RelocateOptions(fromRoot, toRoot)
			}
			newLib = library.NewService(lopts)
		}
		if hadNativeJobs {
			opts := origJobsOpts
			if relocating {
				opts = prevWS.nativeJobs.RelocateOptions(fromRoot, toRoot)
				opts.Allowed = s.mergeConfiguredDataRoots(opts.Allowed)
			}
			newMgr, merr := jobs.NewManager(opts)
			if merr != nil {
				// Decouple library restoration from job-manager restart: still publish
				// the reopened library service so it is never left closed/detached while
				// reporting the job-manager error separately.
				if newLib != nil {
					s.UpdateNativeLibrary(newLib)
				}
				return merr
			}
			if err := s.rebindNativeServices(newMgr, newLib); err != nil {
				closeCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				_ = newMgr.Close(closeCtx)
				cancel()
				if newLib != nil {
					_ = newLib.Close()
				}
				return err
			}
			return nil
		}
		if newLib != nil {
			s.UpdateNativeLibrary(newLib)
		}
		return nil
	}
	if prevWS.nativeLibrary != nil {
		_ = prevWS.nativeLibrary.Close()
	}
	if hadNativeJobs {
		s.detachWorkspaceForMove()
		stopCtx, stopCancel := context.WithTimeout(r.Context(), 5*time.Second)
		s.releaseOwnedNativeJobManager(prevWS.nativeJobs)
		_ = prevWS.nativeJobs.Close(stopCtx)
		stopCancel()
	}

	var (
		newWorkspaceDir string
		remaining       string
		err             error
	)
	if s.cfg.WorkspaceMoveFunc != nil {
		remaining, err = s.cfg.WorkspaceMoveFunc(r.Context(), target, func(ev map[string]any) {
			_ = sw.Emit(ev)
		})
		if err == nil && target.ControlID == "" && target.Folder != "" {
			newWorkspaceDir = filepath.Clean(target.Folder)
		}
	} else {
		newWorkspaceDir, remaining, err = s.defaultMoveWorkspace(r.Context(), snap.bundleRoot, snap.manifest, target, func(ev map[string]any) {
			_ = sw.Emit(ev)
		})
	}
	finalizeRelocatedWorkspace := func(targetWS string) (string, int64, error) {
		// Stop any running managed job server and invalidate the old proxy snapshot BEFORE committing
		// the new workspace location and emitting completion.
		if jm := s.currentJobManager(); jm != nil {
			if jm.ActiveAddress() != nil {
				stopCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				_ = jm.Stop(stopCtx, nil)
				cancel()
			}
			if targetWS != "" {
				jm.UpdateUsersWorkspace(targetWS)
			}
		}
		s.detachWorkspaceForMove()

		// Atomically update workspace path, config path, workspaceMoveRevision, and bundleGeneration
		// BEFORE rebinding native services and emitting completion.
		s.bundleMu.Lock()
		if targetWS != "" {
			s.workspaceDir = targetWS
			if s.configFilePath != "" && oldWS != "" && isSameOrInsidePath(oldWS, s.configFilePath) {
				s.configFilePath = relocatePathPrefix(s.configFilePath, oldWS, targetWS)
			}
		}
		s.workspaceMoveRevision = fmt.Sprintf("rev-%d", time.Now().UnixNano())
		s.bundleGeneration++
		rev := s.workspaceMoveRevision
		gen := s.bundleGeneration
		s.bundleMu.Unlock()
		if rerr := rebindNative(oldWS, targetWS); rerr != nil {
			return rev, gen, rerr
		}
		return rev, gen, nil
	}

	emitComplete := func(rev string, gen int64) {
		complete := map[string]any{"type": "complete", "workspaceMoveRevision": rev, "bundleGeneration": gen}
		if newWorkspaceDir != "" {
			complete["workspacePath"] = newWorkspaceDir
		}
		if remaining != "" {
			complete["remainingSource"] = remaining
		}
		_ = sw.EmitTerminal(complete)
	}
	emitMoveError := func(message string) {
		event := map[string]any{"type": "error", "error": message}
		if newWorkspaceDir != "" && newWorkspaceDir != oldWS {
			event["error"] = fmt.Sprintf("Moved workspace to %s, but %s", newWorkspaceDir, message)
			event["workspacePath"] = newWorkspaceDir
		}
		if remaining != "" {
			event["remainingSource"] = remaining
			event["error"] = fmt.Sprintf("%s The original folder was kept at %s.", event["error"], remaining)
		}
		_ = sw.EmitTerminal(event)
	}
	if err != nil {
		var persistErr, rebindErr error
		if newWorkspaceDir != "" && newWorkspaceDir != oldWS {
			// Recover onto the directory where the files now live, even if saving failed.
			if s.onBeforeWorkspaceLocationRetry != nil {
				s.onBeforeWorkspaceLocationRetry()
			}
			persistErr = s.persistUsersWorkspace(snap.bundleRoot, snap.manifest, newWorkspaceDir)
			var rev string
			var gen int64
			rev, gen, rebindErr = finalizeRelocatedWorkspace(newWorkspaceDir)
			if errors.Is(err, errWorkspaceLocationSave) && persistErr == nil && rebindErr == nil {
				emitComplete(rev, gen)
				return
			}
		} else {
			rebindErr = rebindNative("", "")
		}
		errMsg := err.Error()
		if persistErr != nil {
			errMsg = fmt.Sprintf("%s (could not persist usersWorkspaces: %v)", errMsg, persistErr)
		}
		if rebindErr != nil {
			errMsg = fmt.Sprintf("%s (could not restart job manager: %v)", errMsg, rebindErr)
		}
		emitMoveError(errMsg)
		return
	}
	rev, gen, rerr := finalizeRelocatedWorkspace(newWorkspaceDir)
	if rerr != nil {
		emitMoveError("could not restart job manager: " + rerr.Error())
		return
	}
	emitComplete(rev, gen)
}
