package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

const (
	// ExpectedMigrationVersion MUST equal wgsextract_cli.core.command_migration.MIGRATION_VERSION.
	// Kept in sync by the Python/Go parity test in tests/test_command_migration_cli.py.
	ExpectedMigrationVersion = 12

	// MigrationMarkerSchema matches command_migration.MARKER_SCHEMA.
	MigrationMarkerSchema = "wgsextract.command-migration/1"

	// MigrationMarkerFilename matches command_migration.MARKER_FILENAME.
	MigrationMarkerFilename = "command-migration.json"

	// MigrationInProgressFilename matches command_migration.IN_PROGRESS_FILENAME.
	MigrationInProgressFilename = "command-migration.in-progress.json"

	// MigrationDigestJournalFilename matches command_migration.DIGEST_JOURNAL_FILENAME.
	MigrationDigestJournalFilename = "command-migration.digests.jsonl"

	// CommandMigrationModule is the Python module invoked to rewrite retired command/op names.
	CommandMigrationModule = "wgsextract_cli.core.command_migration"

	// DefaultMigrationTimeout bounds a single startup migration invocation well
	// inside Tauri's 15-second desktop backend startup deadline.
	DefaultMigrationTimeout = 8 * time.Second

	maxMigrationMarkerBytes  = 10 << 20 // 10 MiB
	maxMigrationOutputBytes  = 64 << 10 // 64 KiB
	migrationPipeDrainGrace  = 2 * time.Second
	migrationCancelWaitGrace = 2 * time.Second
	migrationCloseDrainGrace = 500 * time.Millisecond
)

var migrationSkipDirNames = map[string]struct{}{
	".git":          {},
	".pixi":         {},
	"node_modules":  {},
	"__pycache__":   {},
	".venv":         {},
	"venv":          {},
	".mypy_cache":   {},
	".ruff_cache":   {},
	".pytest_cache": {},
}

// StartupMigrationOptions configures pre-NewManager command/op migration on daemon startup.
type StartupMigrationOptions struct {
	// JobsDir is the resolved persistent jobs directory (e.g. <state>/server/jobs).
	JobsDir string
	// StateDir overrides where command-migration.json lives. When empty, resolved via
	// ResolveMigrationStateDir(JobsDir, WorkspaceDir, AppSupportDir).
	StateDir string
	// WorkspaceDir is the user workspace directory (e.g. --workspace-dir).
	WorkspaceDir string
	// AppSupportDir is the optional application support directory (e.g. --app-support-dir).
	AppSupportDir string
	// ConfigPath is the explicit config.toml path forwarded via --config.
	ConfigPath string
	// ExtraRoots lists additional local roots (allowed roots, mygenomes, outdir) to check/migrate.
	ExtraRoots []string
	// ReadOnly skips migration completely without touching the filesystem (e.g. read-only MCP).
	ReadOnly bool
	// Executable is the explicit Python interpreter path (optional; falls back to ResolvePython / python3).
	Executable string
	// ResolvePython lazily resolves an installed runtime Python executable + activation env.
	ResolvePython func() (executable string, extraEnv []string)
	// Env overrides the base environment for Python invocation (optional; scrubbed of GFC_*).
	Env []string
	// Timeout bounds the Python migration subprocess (defaults to DefaultMigrationTimeout).
	Timeout time.Duration
	// RunPython overrides subprocess execution in unit tests (optional).
	RunPython func(ctx context.Context, args []string) error
}

// StartupMigrationOutcome describes the decision taken by EnsureStartupMigration.
type StartupMigrationOutcome struct {
	RanPython bool
	Skipped   string
	StateDir  string
	Stderr    string
}

type migrationMarkerDoc struct {
	Schema               string                       `json:"schema"`
	Version              int                          `json:"version"`
	MigratedRoots        []string                     `json:"migrated_roots"`
	MissingRoots         []string                     `json:"missing_roots"`
	CheckedRootTargets   map[string]string            `json:"checked_root_targets"`
	PendingCohortRepairs map[string]map[string]string `json:"pending_cohort_repairs"`
}

// ResolveMigrationStateDir returns the single authoritative state directory where
// command-migration.json, its lock, and recovery journals live:
//   - When jobsDir has the canonical <state>/server/jobs layout, returns <state>
//     (matching Python's state_directory() where jobs_dir = state_dir / "server" / "jobs").
//   - When jobsDir has a custom non-server/jobs layout, returns filepath.Dir(jobsDir).
//   - Otherwise falls back to workspaceDir or appSupportDir.
func ResolveMigrationStateDir(jobsDir, workspaceDir, appSupportDir string) string {
	cleanedJobs := cleanNonEmptyPath(jobsDir)
	if cleanedJobs != "" {
		parent := filepath.Dir(cleanedJobs)
		if filepath.Base(cleanedJobs) == "jobs" && filepath.Base(parent) == "server" {
			grandparent := filepath.Dir(parent)
			if grandparent != "" && grandparent != parent {
				return grandparent
			}
		}
		return parent
	}
	if ws := cleanNonEmptyPath(workspaceDir); ws != "" {
		return ws
	}
	if sup := cleanNonEmptyPath(appSupportDir); sup != "" {
		return sup
	}
	return ""
}

// EnsureStartupMigration runs one-time on-disk command/op name migration before
// jobs.NewManager loads JobsDir. It uses a < 0.1ms Go fast-path to skip spawning
// Python whenever the migration marker is already at ExpectedMigrationVersion and
// covers all existing target roots, or when the target directories have no migratable
// records yet.
func EnsureStartupMigration(ctx context.Context, opts StartupMigrationOptions) (StartupMigrationOutcome, error) {
	if opts.ReadOnly {
		return StartupMigrationOutcome{Skipped: "read_only"}, nil
	}
	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = DefaultMigrationTimeout
	}
	if ctx == nil {
		ctx = context.Background()
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	if err := runCtx.Err(); err != nil {
		return StartupMigrationOutcome{}, fmt.Errorf("startup command migration %w", err)
	}

	jobsDir := cleanNonEmptyPath(opts.JobsDir)
	if jobsDir == "" {
		return StartupMigrationOutcome{Skipped: "no_jobs_dir"}, nil
	}
	if isNetworkRootPath(jobsDir) {
		return StartupMigrationOutcome{Skipped: "network_path"}, nil
	}

	stateDir := cleanNonEmptyPath(opts.StateDir)
	if stateDir == "" {
		stateDir = ResolveMigrationStateDir(jobsDir, opts.WorkspaceDir, opts.AppSupportDir)
	}
	out := StartupMigrationOutcome{StateDir: stateDir}
	if stateDir == "" || isNetworkRootPath(stateDir) {
		out.Skipped = "no_state_dir"
		return out, nil
	}

	workspaceDir := cleanNonEmptyPath(opts.WorkspaceDir)
	if isNetworkRootPath(workspaceDir) {
		workspaceDir = ""
	}
	configPath := strings.TrimSpace(opts.ConfigPath)

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration %w", err)
	}
	rawConfigRoots, rawConfigExcludes := readMigrationConfig(configPath)
	excludedRoots := resolveExcludedPaths(rawConfigExcludes)

	extraRoots := filterExcludedRoots(collectExistingLocalRoots(opts.ExtraRoots), excludedRoots)
	configRoots := filterExcludedRoots(collectExistingLocalRoots(rawConfigRoots), excludedRoots)
	stateManifests := collectExistingStateManifests(stateDir, excludedRoots)

	jobsExists := isExistingDir(jobsDir) && !isPathExcluded(jobsDir, excludedRoots)
	wsExists := workspaceDir != "" && isExistingDir(workspaceDir) && !isPathExcluded(workspaceDir, excludedRoots)
	if !jobsExists && !wsExists && len(extraRoots) == 0 && len(configRoots) == 0 && len(stateManifests) == 0 {
		out.Skipped = "no_candidates"
		return out, nil
	}

	if jobsExists && !dirEffectiveWritable(jobsDir) {
		out.Skipped = "not_writable"
		return out, nil
	}
	if !dirOrNearestAncestorWritable(stateDir) {
		out.Skipped = "not_writable"
		return out, nil
	}

	requiredRoots := make([]string, 0, 2+len(extraRoots)+len(configRoots)+len(stateManifests))
	if jobsExists {
		requiredRoots = append(requiredRoots, jobsDir)
	}
	if wsExists {
		requiredRoots = append(requiredRoots, workspaceDir)
	}
	requiredRoots = append(requiredRoots, extraRoots...)
	requiredRoots = append(requiredRoots, configRoots...)
	requiredRoots = append(requiredRoots, stateManifests...)
	requiredRoots = dedupePaths(requiredRoots)

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration %w", err)
	}
	inProgressPath := filepath.Join(stateDir, MigrationInProgressFilename)
	digestJournalPath := filepath.Join(stateDir, MigrationDigestJournalFilename)
	hasPendingRecovery := pathExists(inProgressPath) || pathExists(digestJournalPath)

	if !hasPendingRecovery {
		markerPath := filepath.Join(stateDir, MigrationMarkerFilename)
		if isMigrationMarkerCurrent(markerPath, requiredRoots) {
			out.Skipped = "marker_current"
			return out, nil
		}

		hasCandidates, err := hasMigratableCandidates(
			runCtx, jobsDir, stateDir, workspaceDir, extraRoots, configRoots, stateManifests, excludedRoots,
		)
		if err != nil {
			return out, fmt.Errorf("startup command migration discovery %w", err)
		}
		if !hasCandidates {
			out.Skipped = "no_candidates"
			return out, nil
		}
	}

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration %w", err)
	}
	remaining := timeout
	if dl, ok := runCtx.Deadline(); ok {
		remaining = time.Until(dl)
		if remaining <= 0 {
			return out, fmt.Errorf("startup command migration %w", context.DeadlineExceeded)
		}
	}
	lockTimeoutSecs := migrationLockTimeoutSeconds(remaining)

	args := []string{
		"-m", CommandMigrationModule,
		"--state-dir", stateDir,
		"--jobs-dir", jobsDir,
		"--lock-timeout", strconv.FormatFloat(lockTimeoutSecs, 'f', 2, 64),
		"--isolated",
	}
	if workspaceDir != "" {
		args = append(args, "--workspace-dir", workspaceDir)
	}
	if configPath != "" {
		args = append(args, "--config", configPath)
	}
	for _, root := range extraRoots {
		args = append(args, "--extra-root", root)
	}

	out.RanPython = true
	if opts.RunPython != nil {
		if err := opts.RunPython(runCtx, args); err != nil {
			return out, err
		}
		return out, nil
	}
	stderrText, err := runCommandMigrationPython(runCtx, opts, args)
	out.Stderr = stderrText
	if err != nil {
		return out, err
	}
	return out, nil
}

func migrationLockTimeoutSeconds(timeout time.Duration) float64 {
	if timeout <= 0 {
		return 0
	}
	lockTimeout := timeout
	if timeout > 2*time.Second {
		lockTimeout = timeout - 2*time.Second
	} else {
		lockTimeout = timeout / 2
	}
	return lockTimeout.Seconds()
}

// limitedDiscardWriter retains up to limit bytes and discards any further writes
// while always reporting all bytes consumed so OS pipes drain to EOF without deadlock.
type limitedDiscardWriter struct {
	mu    sync.Mutex
	limit int
	buf   bytes.Buffer
}

func (w *limitedDiscardWriter) Write(p []byte) (int, error) {
	total := len(p)
	w.mu.Lock()
	if rem := w.limit - w.buf.Len(); rem > 0 {
		if len(p) > rem {
			p = p[:rem]
		}
		_, _ = w.buf.Write(p)
	}
	w.mu.Unlock()
	return total, nil
}

func (w *limitedDiscardWriter) String() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.buf.String()
}

func runCommandMigrationPython(ctx context.Context, opts StartupMigrationOptions, args []string) (string, error) {
	executable := strings.TrimSpace(opts.Executable)
	effectiveEnv := opts.Env
	if executable == "" && opts.ResolvePython != nil {
		if resolvedExe, resolvedEnv := opts.ResolvePython(); resolvedExe != "" {
			executable = resolvedExe
			if effectiveEnv == nil && resolvedEnv != nil {
				effectiveEnv = resolvedEnv
			}
		}
	}
	if executable == "" {
		if runtime.GOOS == "windows" {
			executable = "python"
		} else {
			executable = "python3"
		}
	}

	resolved, err := runner.PlatformCommand(executable, args)
	if err != nil {
		return "", fmt.Errorf("resolve python executable %q: %w", executable, err)
	}

	stdoutR, stdoutW, err := os.Pipe()
	if err != nil {
		return "", fmt.Errorf("create migration stdout pipe: %w", err)
	}
	stderrR, stderrW, err := os.Pipe()
	if err != nil {
		_ = stdoutR.Close()
		_ = stdoutW.Close()
		return "", fmt.Errorf("create migration stderr pipe: %w", err)
	}

	cmd := exec.Command(resolved.Executable, resolved.Args...)
	cmd.Env = pythonBridgeEnvWithDir(effectiveEnv, resolved.Executable, "")
	cmd.Stdout = stdoutW
	cmd.Stderr = stderrW
	runner.ConfigureProcessGroup(cmd, false)

	if err := cmd.Start(); err != nil {
		_ = stdoutR.Close()
		_ = stdoutW.Close()
		_ = stderrR.Close()
		_ = stderrW.Close()
		return "", fmt.Errorf("start python command migration: %w", err)
	}
	proc := cmd.Process
	childPID := 0
	if proc != nil {
		childPID = proc.Pid
	}
	// Close parent copies of the write ends immediately so EOF is observed as soon
	// as the child (and any descendants) close their streams.
	_ = stdoutW.Close()
	_ = stderrW.Close()

	stderrWriter := &limitedDiscardWriter{limit: maxMigrationOutputBytes}
	stdoutDone := make(chan struct{})
	stderrDone := make(chan struct{})
	go func() {
		defer close(stdoutDone)
		_, _ = io.Copy(io.Discard, stdoutR)
	}()
	go func() {
		defer close(stderrDone)
		_, _ = io.Copy(stderrWriter, stderrR)
	}()
	drainDone := make(chan struct{})
	go func() {
		<-stdoutDone
		<-stderrDone
		close(drainDone)
	}()

	waitCh := make(chan error, 1)
	go func() {
		waitCh <- cmd.Wait()
	}()

	var (
		waitErr        error
		termErr        error
		terminatedTree bool
	)
	terminateTree := func() {
		if terminatedTree || childPID <= 0 {
			return
		}
		terminatedTree = true
		termCtx, termCancel := context.WithTimeout(context.Background(), migrationCancelWaitGrace)
		termErr = runner.TerminateProcessTree(termCtx, childPID, 500*time.Millisecond)
		termCancel()
	}

	drainPipes := func(drainCtx context.Context, grace time.Duration) {
		timer := time.NewTimer(grace)
		defer timer.Stop()
		var doneCh <-chan struct{}
		if drainCtx != nil {
			doneCh = drainCtx.Done()
		}
		select {
		case <-drainDone:
			return
		case <-doneCh:
			terminateTree()
		case <-timer.C:
			terminateTree()
		}
		_ = stdoutR.Close()
		_ = stderrR.Close()
		closeTimer := time.NewTimer(migrationCloseDrainGrace)
		defer closeTimer.Stop()
		select {
		case <-drainDone:
		case <-closeTimer.C:
		}
	}

	select {
	case waitErr = <-waitCh:
		drainPipes(ctx, migrationPipeDrainGrace)
		_ = stdoutR.Close()
		_ = stderrR.Close()
	case <-ctx.Done():
		terminateTree()
		waitTimer := time.NewTimer(migrationCancelWaitGrace)
		select {
		case waitErr = <-waitCh:
		case <-waitTimer.C:
			if proc != nil {
				_ = proc.Kill()
			}
			_ = stdoutR.Close()
			_ = stderrR.Close()
			reapTimer := time.NewTimer(migrationCloseDrainGrace)
			select {
			case waitErr = <-waitCh:
			case <-reapTimer.C:
			}
			reapTimer.Stop()
		}
		waitTimer.Stop()
		drainPipes(nil, migrationCloseDrainGrace)
		_ = stdoutR.Close()
		_ = stderrR.Close()
	}

	scrubbedStderr := strings.TrimSpace(jobserver.ScrubToken(stderrWriter.String()))

	if ctx.Err() != nil {
		if termErr != nil {
			return scrubbedStderr, fmt.Errorf("python command migration %w (terminate process tree: %v)", ctx.Err(), termErr)
		}
		return scrubbedStderr, fmt.Errorf("python command migration %w", ctx.Err())
	}
	if waitErr != nil {
		detail := scrubbedStderr
		if len(detail) > 256 {
			detail = detail[:256]
		}
		if detail != "" {
			return scrubbedStderr, fmt.Errorf("python command migration failed: %s", detail)
		}
		return scrubbedStderr, fmt.Errorf("python command migration failed: %w", waitErr)
	}
	return scrubbedStderr, nil
}

func isMigrationMarkerCurrent(markerPath string, requiredRoots []string) bool {
	markerDir := filepath.Dir(markerPath)
	if pathExists(filepath.Join(markerDir, MigrationInProgressFilename)) ||
		pathExists(filepath.Join(markerDir, MigrationDigestJournalFilename)) {
		return false
	}

	info, err := os.Lstat(markerPath)
	if err != nil || !info.Mode().IsRegular() || info.Size() > maxMigrationMarkerBytes {
		return false
	}
	raw, err := os.ReadFile(markerPath)
	if err != nil {
		return false
	}
	var doc migrationMarkerDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		return false
	}
	if doc.Schema != MigrationMarkerSchema || doc.Version < ExpectedMigrationVersion {
		return false
	}

	for _, missing := range doc.MissingRoots {
		trimmed := strings.TrimSpace(missing)
		if trimmed == "" || isNetworkRootPath(trimmed) {
			continue
		}
		expanded := expandUserPath(trimmed)
		if _, serr := os.Stat(expanded); !errors.Is(serr, os.ErrNotExist) {
			return false
		}
	}

	migratedSet := make(map[string]struct{}, len(doc.MigratedRoots))
	for _, item := range doc.MigratedRoots {
		if trimmed := strings.TrimSpace(item); trimmed != "" {
			migratedSet[normMigrationPathKey(trimmed)] = struct{}{}
		}
	}
	checkedTargets := make(map[string]string, len(doc.CheckedRootTargets))
	for k, v := range doc.CheckedRootTargets {
		if strings.TrimSpace(k) != "" && strings.TrimSpace(v) != "" {
			checkedTargets[normMigrationPathKey(k)] = v
		}
	}
	pendingRepairRoots := make(map[string]struct{}, len(doc.PendingCohortRepairs))
	for root, digests := range doc.PendingCohortRepairs {
		if strings.TrimSpace(root) != "" && len(digests) > 0 {
			pendingRepairRoots[normMigrationPathKey(root)] = struct{}{}
		}
	}

	for _, root := range requiredRoots {
		anchored, err := anchorLocalRoot(root)
		if err != nil {
			return false
		}
		expected := anchored
		if recorded, ok := checkedTargets[normMigrationPathKey(anchored)]; ok {
			expected = recorded
		}
		expectedKey := normMigrationPathKey(expected)
		if _, ok := migratedSet[expectedKey]; !ok {
			return false
		}
		if _, pending := pendingRepairRoots[expectedKey]; pending {
			return false
		}
		actual, err := filepath.EvalSymlinks(anchored)
		if err != nil {
			return false
		}
		if normMigrationPathKey(actual) != expectedKey {
			return false
		}
	}
	return true
}

func forEachDirEntry(ctx context.Context, dir string, visit func(os.DirEntry) (bool, error)) (found bool, openErr error, ctxErr error) {
	if err := ctx.Err(); err != nil {
		return false, nil, err
	}
	f, err := os.Open(dir)
	if err != nil {
		return false, err, nil
	}
	defer f.Close()
	for {
		if err := ctx.Err(); err != nil {
			return false, nil, err
		}
		entries, readErr := f.ReadDir(256)
		for _, entry := range entries {
			if err := ctx.Err(); err != nil {
				return false, nil, err
			}
			ok, err := visit(entry)
			if err != nil {
				return false, nil, err
			}
			if ok {
				return true, nil, nil
			}
		}
		if errors.Is(readErr, io.EOF) {
			return false, nil, nil
		}
		if readErr != nil {
			return false, readErr, nil
		}
	}
}

func hasMigratableCandidates(
	ctx context.Context,
	jobsDir, stateDir, workspaceDir string,
	extraRoots, configRoots, stateManifests, excludedRoots []string,
) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if len(stateManifests) > 0 {
		return true, nil
	}
	if !isPathExcluded(jobsDir, excludedRoots) {
		found, err := dirHasMigratableCandidates(ctx, jobsDir)
		if err != nil || found {
			return found, err
		}
	}
	if workspaceDir != "" && !isPathExcluded(workspaceDir, excludedRoots) {
		found, err := rootHasMigratableCandidates(ctx, workspaceDir, jobsDir, stateDir, excludedRoots)
		if err != nil || found {
			return found, err
		}
	}
	for _, root := range extraRoots {
		found, err := rootHasMigratableCandidates(ctx, root, jobsDir, stateDir, excludedRoots)
		if err != nil || found {
			return found, err
		}
	}
	for _, root := range configRoots {
		found, err := rootHasMigratableCandidates(ctx, root, jobsDir, stateDir, excludedRoots)
		if err != nil || found {
			return found, err
		}
	}
	return false, nil
}

func dirHasMigratableCandidates(ctx context.Context, dir string) (bool, error) {
	found, openErr, ctxErr := forEachDirEntry(ctx, dir, func(entry os.DirEntry) (bool, error) {
		name := entry.Name()
		lower := strings.ToLower(name)
		if entry.IsDir() {
			if _, skip := migrationSkipDirNames[name]; skip {
				return false, nil
			}
			return dirHasAnyEntry(ctx, filepath.Join(dir, name))
		}
		if name == ownerGuardFilename || strings.HasPrefix(lower, "command-migration.") {
			return false, nil
		}
		if strings.HasSuffix(lower, ".json") || name == "wgsextract-sample.toml" {
			return true, nil
		}
		return false, nil
	})
	if ctxErr != nil {
		return false, ctxErr
	}
	if openErr != nil {
		return !errors.Is(openErr, os.ErrNotExist), nil
	}
	return found, nil
}

func rootHasMigratableCandidates(ctx context.Context, root, jobsDir, stateDir string, excludedRoots []string) (bool, error) {
	resolvedJobs := resolvedPathKeyOrEmpty(jobsDir)
	resolvedServerDir := resolvedPathKeyOrEmpty(filepath.Join(stateDir, "server"))
	resolvedJobsParent := ""
	if filepath.Base(jobsDir) == "jobs" && filepath.Base(filepath.Dir(jobsDir)) == "server" {
		resolvedJobsParent = resolvedPathKeyOrEmpty(filepath.Dir(jobsDir))
	}
	found, openErr, ctxErr := forEachDirEntry(ctx, root, func(entry os.DirEntry) (bool, error) {
		name := entry.Name()
		lower := strings.ToLower(name)
		if entry.IsDir() {
			if _, skip := migrationSkipDirNames[name]; skip {
				return false, nil
			}
			child := filepath.Join(root, name)
			if isPathExcluded(child, excludedRoots) {
				return false, nil
			}
			childKey := resolvedPathKeyOrEmpty(child)
			if resolvedJobs != "" && childKey == resolvedJobs {
				return false, nil
			}
			if (resolvedServerDir != "" && childKey == resolvedServerDir) ||
				(resolvedJobsParent != "" && childKey == resolvedJobsParent) {
				return serverDirHasExtraCandidates(ctx, child, resolvedJobs, excludedRoots)
			}
			return dirHasAnyEntry(ctx, child)
		}
		if name == "config.toml" || name == ".users-workspace" || name == ownerGuardFilename ||
			strings.HasPrefix(lower, "command-migration.") {
			return false, nil
		}
		if strings.HasSuffix(lower, ".json") || name == "wgsextract-sample.toml" {
			return true, nil
		}
		return false, nil
	})
	if ctxErr != nil {
		return false, ctxErr
	}
	if openErr != nil {
		return !errors.Is(openErr, os.ErrNotExist), nil
	}
	return found, nil
}

func serverDirHasExtraCandidates(ctx context.Context, serverDir, resolvedJobsKey string, excludedRoots []string) (bool, error) {
	found, openErr, ctxErr := forEachDirEntry(ctx, serverDir, func(entry os.DirEntry) (bool, error) {
		name := entry.Name()
		lower := strings.ToLower(name)
		if entry.IsDir() {
			child := filepath.Join(serverDir, name)
			if isPathExcluded(child, excludedRoots) {
				return false, nil
			}
			if resolvedJobsKey != "" && resolvedPathKeyOrEmpty(child) == resolvedJobsKey {
				return false, nil
			}
			if strings.HasPrefix(name, "wgsextractd-port-") {
				return false, nil
			}
			return dirHasAnyEntry(ctx, child)
		}
		switch lower {
		case "library.json", "server.json", "mcp.json", ownerGuardFilename:
			return false, nil
		}
		if strings.HasPrefix(lower, "command-migration.") {
			return false, nil
		}
		if strings.HasSuffix(lower, ".json") {
			return true, nil
		}
		return false, nil
	})
	if ctxErr != nil {
		return false, ctxErr
	}
	if openErr != nil {
		return !errors.Is(openErr, os.ErrNotExist), nil
	}
	return found, nil
}

func dirHasAnyEntry(ctx context.Context, dir string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	f, err := os.Open(dir)
	if err != nil {
		return !errors.Is(err, os.ErrNotExist), nil
	}
	defer f.Close()
	names, err := f.Readdirnames(1)
	if err != nil && !errors.Is(err, io.EOF) {
		return true, nil
	}
	return len(names) > 0, nil
}

// readMigrationConfig extracts target roots and excluded directories from config.toml,
// supporting all Python CONFIG_ALIASES from src/wgsextract_cli/core/config.py.
func readMigrationConfig(configPath string) (roots []string, excludes []string) {
	if configPath == "" {
		return nil, nil
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return nil, nil
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return nil, nil
	}

	resolveAliasKey := func(canonical string, aliases ...string) string {
		if rawVal, exists := doc[canonical]; exists {
			if s, ok := rawVal.(string); ok {
				return strings.TrimSpace(s)
			}
			return ""
		}
		for _, alias := range aliases {
			if rawVal, exists := doc[alias]; exists {
				if s, ok := rawVal.(string); ok {
					return strings.TrimSpace(s)
				}
				return ""
			}
		}
		return ""
	}

	if v := resolveAliasKey("mygenomes_library", "dataset_library", "genome_library", "genomes"); v != "" {
		roots = append(roots, v)
	}
	if v := resolveAliasKey("output_directory", "outdir"); v != "" {
		roots = append(roots, v)
	}
	if val, ok := doc["server_allowed_paths"]; ok && val != nil {
		switch typed := val.(type) {
		case string:
			if strings.TrimSpace(typed) != "" {
				roots = append(roots, typed)
			}
		case []any:
			for _, item := range typed {
				if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
					roots = append(roots, s)
				}
			}
		}
	}

	if v := resolveAliasKey("reference_library", "reflib"); v != "" {
		excludes = append(excludes, v)
	}
	if v := resolveAliasKey("reference_genome_library"); v != "" {
		excludes = append(excludes, v)
	}
	if v := resolveAliasKey("temp_directory"); v != "" {
		excludes = append(excludes, v)
	}
	return roots, excludes
}

func resolveExcludedPaths(raw []string) []string {
	if len(raw) == 0 {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" || isNetworkRootPath(trimmed) {
			continue
		}
		expanded := expandUserPath(trimmed)
		if isNetworkRootPath(expanded) {
			continue
		}
		abs, err := filepath.Abs(expanded)
		if err != nil {
			continue
		}
		cleaned := filepath.Clean(abs)
		if eval, err := filepath.EvalSymlinks(cleaned); err == nil {
			out = append(out, filepath.Clean(eval))
		} else if _, statErr := os.Lstat(cleaned); statErr == nil {
			out = append(out, cleaned)
		}
	}
	return dedupePaths(out)
}

func isPathExcluded(p string, excludedRoots []string) bool {
	if p == "" || len(excludedRoots) == 0 {
		return false
	}
	abs, err := filepath.Abs(expandUserPath(p))
	if err != nil {
		return false
	}
	resolved := filepath.Clean(abs)
	if eval, err := filepath.EvalSymlinks(resolved); err == nil {
		resolved = filepath.Clean(eval)
	}
	for _, excl := range excludedRoots {
		if isSubpathOrEqual(excl, resolved) {
			return true
		}
	}
	return false
}

func splitCleanedPathComponents(p string) (volume string, rooted bool, parts []string) {
	cleaned := filepath.Clean(p)
	vol := filepath.VolumeName(cleaned)
	rest := cleaned[len(vol):]
	sep := string(filepath.Separator)
	if strings.HasPrefix(rest, sep) {
		rooted = true
		rest = strings.TrimPrefix(rest, sep)
	}
	if rest == "" || rest == "." {
		return vol, rooted, nil
	}
	rawParts := strings.Split(rest, sep)
	parts = make([]string, 0, len(rawParts))
	for _, part := range rawParts {
		if part != "" {
			parts = append(parts, part)
		}
	}
	return vol, rooted, parts
}

func isSubpathOrEqual(base, target string) bool {
	if base == "" || target == "" {
		return false
	}
	baseVol, baseRooted, baseParts := splitCleanedPathComponents(base)
	targetVol, targetRooted, targetParts := splitCleanedPathComponents(target)
	if baseVol != targetVol || baseRooted != targetRooted {
		return false
	}
	if len(baseParts) > len(targetParts) {
		return false
	}
	for i := range baseParts {
		if baseParts[i] != targetParts[i] {
			return false
		}
	}
	return true
}

func filterExcludedRoots(roots, excludedRoots []string) []string {
	if len(roots) == 0 || len(excludedRoots) == 0 {
		return roots
	}
	out := make([]string, 0, len(roots))
	for _, root := range roots {
		if isPathExcluded(root, excludedRoots) {
			continue
		}
		out = append(out, root)
	}
	return out
}

func collectExistingStateManifests(stateDir string, excludedRoots []string) []string {
	var out []string
	for _, name := range []string{"last-run.json", "last-failed-run.json"} {
		candidate := filepath.Join(stateDir, name)
		info, err := os.Lstat(candidate)
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		if isPathExcluded(candidate, excludedRoots) {
			continue
		}
		out = append(out, candidate)
	}
	return out
}

func collectExistingLocalRoots(raw []string) []string {
	if len(raw) == 0 {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" || isNetworkRootPath(trimmed) {
			continue
		}
		expanded := expandUserPath(trimmed)
		if isNetworkRootPath(expanded) {
			continue
		}
		cleaned := filepath.Clean(expanded)
		if isExistingDir(cleaned) {
			out = append(out, cleaned)
		}
	}
	return dedupePaths(out)
}

func dedupePaths(paths []string) []string {
	if len(paths) <= 1 {
		return paths
	}
	seen := make(map[string]struct{}, len(paths))
	out := make([]string, 0, len(paths))
	for _, p := range paths {
		key := normMigrationPathKey(p)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		out = append(out, p)
	}
	return out
}

func cleanNonEmptyPath(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	return filepath.Clean(expandUserPath(trimmed))
}

func expandUserPath(raw string) string {
	if !strings.HasPrefix(raw, "~") {
		return raw
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return raw
	}
	if raw == "~" {
		return home
	}
	if raw[1] == '/' || raw[1] == '\\' {
		return filepath.Join(home, raw[2:])
	}
	return raw
}

func isNetworkRootPath(raw string) bool {
	if raw == "" {
		return false
	}
	return strings.HasPrefix(raw, `\\`) || strings.HasPrefix(raw, `//`)
}

func anchorLocalRoot(raw string) (string, error) {
	expanded := expandUserPath(raw)
	abs, err := filepath.Abs(expanded)
	if err != nil {
		return "", err
	}
	return filepath.Clean(abs), nil
}

// normMigrationPathKey normalizes path separators conservatively without folding
// case so case-sensitive Windows directories never falsely match a differing
// spelling in the migration marker.
func normMigrationPathKey(p string) string {
	return filepath.Clean(p)
}

func resolvedPathKeyOrEmpty(p string) string {
	if p == "" {
		return ""
	}
	abs, err := filepath.Abs(p)
	if err != nil {
		return ""
	}
	if eval, err := filepath.EvalSymlinks(abs); err == nil {
		return normMigrationPathKey(eval)
	}
	return normMigrationPathKey(abs)
}

func isExistingDir(path string) bool {
	if path == "" {
		return false
	}
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

func pathExists(path string) bool {
	if path == "" {
		return false
	}
	_, err := os.Lstat(path)
	return err == nil
}

func dirOrNearestAncestorWritable(dir string) bool {
	cur := filepath.Clean(dir)
	for {
		info, err := os.Stat(cur)
		if err == nil {
			if !info.IsDir() {
				return false
			}
			return dirEffectiveWritable(cur)
		}
		if !errors.Is(err, os.ErrNotExist) {
			return false
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return false
		}
		cur = parent
	}
}
