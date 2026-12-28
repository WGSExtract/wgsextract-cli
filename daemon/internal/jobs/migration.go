package jobs

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
)

const (
	// ExpectedMigrationVersion MUST equal wgsextract_cli.core.command_migration.MIGRATION_VERSION.
	// Kept in sync by the Python/Go parity test in tests/test_command_migration_cli.py.
	ExpectedMigrationVersion = 16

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

	// Matches command_migration._MAX_MARKER_READ_BYTES; that writes at most 8 MiB.
	maxMigrationMarkerBytes  = 64 << 20
	maxMigrationConfigBytes  = 10 << 20 // 10 MiB
	maxMigrationOutputBytes  = 64 << 10 // 64 KiB
	migrationPipeDrainGrace  = 2 * time.Second
	migrationCancelWaitGrace = 2 * time.Second
	migrationCloseDrainGrace = 500 * time.Millisecond
)

var (
	errNotRegularMigrationFile = errors.New("not a regular file or exceeds size limit")
	migrationReadRegularFile   = readRegularFileSync
	migrationCanonicalRoot     = confined.CanonicalRoot
	migrationAfterDirEntry     func(ctx context.Context, path string)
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
	// ExcludeDirs lists additional local directories to exclude from migration
	// (e.g. inherited reference_library / temp_directory from merged startup config).
	ExcludeDirs []string
	// ReadOnly skips migration completely without touching the filesystem (e.g. read-only MCP).
	ReadOnly bool
	// Executable is the explicit Python interpreter path (optional; falls back to ResolvePython / python3).
	Executable string
	// ResolvePython lazily resolves an installed runtime Python executable + activation env.
	ResolvePython func() (executable string, extraEnv []string, err error)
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

// ErrNewerData reports saved data that a later release migrated, or began
// migrating. This release can't tell what changed, so it must not write there.
var ErrNewerData = errors.New("this data was written by a newer WGS Extract")

// ErrUnreadableMarker reports a marker that exists but doesn't say which release
// migrated the data. It is never treated as absent.
var ErrUnreadableMarker = errors.New("cannot tell which WGS Extract version last updated this data, so nothing was changed")

// RefuseNewerData returns ErrNewerData or ErrUnreadableMarker when this release
// must not write to the data that any of stateDirs tracks. It only reads. Call it
// before a process's first write; empty names are ignored.
func RefuseNewerData(ctx context.Context, stateDirs ...string) error {
	seen := make(map[string]struct{}, len(stateDirs))
	for _, raw := range stateDirs {
		dir := cleanNonEmptyPath(raw)
		if _, done := seen[dir]; dir == "" || done {
			continue
		}
		seen[dir] = struct{}{}
		for _, name := range []string{MigrationMarkerFilename, MigrationInProgressFilename} {
			if err := checkMarkerVersion(ctx, filepath.Join(dir, name)); err != nil {
				return err
			}
		}
	}
	return nil
}

func checkMarkerVersion(ctx context.Context, path string) error {
	unreadable := func(reason string) error {
		return fmt.Errorf("%w: %s can't be read (%s). Restore the file from a backup. If you have never used a newer WGS Extract with this folder, you can delete the file instead",
			ErrUnreadableMarker, path, reason)
	}
	raw, err := readMarker(ctx, path)
	if isAbsent(err) {
		return nil
	}
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return ctxErr
		}
		if errors.Is(err, confined.ErrOnlineOnly) {
			return unreadable("it is stored online only; download it first")
		}
		return unreadable("not a readable file, or too large")
	}
	var doc struct {
		Schema  string `json:"schema"`
		Version *int   `json:"version"`
	}
	if json.Unmarshal(raw, &doc) != nil || doc.Schema != MigrationMarkerSchema || doc.Version == nil {
		return unreadable("damaged")
	}
	if *doc.Version > ExpectedMigrationVersion {
		return fmt.Errorf("%w (data version %d; this version supports up to %d). Update WGS Extract to use it: %s",
			ErrNewerData, *doc.Version, ExpectedMigrationVersion, filepath.Dir(path))
	}
	return nil
}

func isAbsent(err error) bool {
	return errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ENOTDIR)
}

// readMarker retries, because another process replacing the file looks like a failed read.
func readMarker(ctx context.Context, path string) (raw []byte, err error) {
	for attempt := range 5 {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(50 * time.Millisecond):
			}
		}
		raw, err = readBounded(ctx, func() ([]byte, error) { return readMarkerSync(path) })
		if err == nil || isAbsent(err) || errors.Is(err, confined.ErrOnlineOnly) || ctx.Err() != nil {
			return raw, err
		}
	}
	return nil, err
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

	if isNetworkRootPath(expandUserPath(strings.TrimSpace(opts.JobsDir))) {
		return StartupMigrationOutcome{Skipped: "network_path"}, nil
	}
	jobsDir := cleanNonEmptyPath(opts.JobsDir)
	if jobsDir == "" {
		return StartupMigrationOutcome{Skipped: "no_jobs_dir"}, nil
	}
	if isNetworkRootPath(jobsDir) {
		return StartupMigrationOutcome{Skipped: "network_path"}, nil
	}

	if isNetworkRootPath(expandUserPath(strings.TrimSpace(opts.StateDir))) {
		return StartupMigrationOutcome{Skipped: "no_state_dir"}, nil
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
	if err := RefuseNewerData(runCtx, stateDir); err != nil {
		return out, err
	}

	workspaceDir := cleanNonEmptyPath(opts.WorkspaceDir)
	if isNetworkRootPath(expandUserPath(strings.TrimSpace(opts.WorkspaceDir))) {
		workspaceDir = ""
	}
	configPath := strings.TrimSpace(opts.ConfigPath)

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration %w", err)
	}
	rawConfigRoots, rawConfigExcludes, configUsable, err := readMigrationConfig(runCtx, configPath)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	combinedExcludes := make([]string, 0, len(rawConfigExcludes)+len(opts.ExcludeDirs))
	combinedExcludes = append(combinedExcludes, rawConfigExcludes...)
	combinedExcludes = append(combinedExcludes, opts.ExcludeDirs...)
	excludedRoots, err := resolveExcludedPaths(runCtx, combinedExcludes)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}

	extraExisting, err := collectExistingLocalRoots(runCtx, opts.ExtraRoots)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	extraRoots, err := filterExcludedRoots(runCtx, extraExisting, excludedRoots)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	configExisting, err := collectExistingLocalRoots(runCtx, rawConfigRoots)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	configRoots, err := filterExcludedRoots(runCtx, configExisting, excludedRoots)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	stateManifests, err := collectExistingStateManifests(runCtx, stateDir, excludedRoots)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	hasPendingRecovery := pathExists(filepath.Join(stateDir, MigrationInProgressFilename)) || pathExists(filepath.Join(stateDir, MigrationDigestJournalFilename))
	jobsExists := isExistingDir(jobsDir) && !isPathExcluded(jobsDir, excludedRoots)
	wsExists := workspaceDir != "" && isExistingDir(workspaceDir) && !isPathExcluded(workspaceDir, excludedRoots)
	if !hasPendingRecovery && !jobsExists && !wsExists && len(extraRoots) == 0 && len(configRoots) == 0 && len(stateManifests) == 0 {
		out.Skipped = "no_candidates"
		return out, nil
	}

	if err := runCtx.Err(); err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	if jobsExists && !dirEffectiveWritable(jobsDir) {
		out.Skipped = "not_writable"
		return out, nil
	}
	stateWritable, err := dirOrNearestAncestorWritable(runCtx, stateDir)
	if err != nil {
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}
	if !stateWritable {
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
		return out, fmt.Errorf("startup command migration discovery %w", err)
	}

	if !hasPendingRecovery {
		markerPath := filepath.Join(stateDir, MigrationMarkerFilename)
		markerCurrent, err := isMigrationMarkerCurrent(runCtx, markerPath, requiredRoots)
		if err != nil {
			return out, fmt.Errorf("startup command migration discovery %w", err)
		}
		if markerCurrent {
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
	if configUsable && configPath != "" {
		args = append(args, "--config", configPath)
	}
	for _, root := range extraRoots {
		args = append(args, "--extra-root", root)
	}
	for _, excl := range collectLocalExcludeFlags(opts.ExcludeDirs) {
		args = append(args, "--exclude-dir", excl)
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

var migrationStartPython = StartHardenedPython // test seam for real subprocess timing

func runCommandMigrationPython(ctx context.Context, opts StartupMigrationOptions, args []string) (string, error) {
	executable := strings.TrimSpace(opts.Executable)
	effectiveEnv := opts.Env
	if executable == "" && opts.ResolvePython != nil {
		resolvedExe, resolvedEnv, resolveErr := opts.ResolvePython()
		if resolveErr != nil {
			return "", resolveErr
		}
		if resolvedExe != "" {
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

	proc, err := migrationStartPython(ctx, PythonLaunchOptions{
		Executable:         executable,
		Args:               args,
		Env:                effectiveEnv,
		CaptureStdout:      true,
		CaptureStderr:      true,
		TerminationGrace:   500 * time.Millisecond,
		TerminationTimeout: migrationCancelWaitGrace,
	})
	if err != nil {
		if ctx.Err() != nil {
			return "", fmt.Errorf("python command migration %w", ctx.Err())
		}
		return "", fmt.Errorf("start python command migration: %w", err)
	}

	stderrWriter := &limitedDiscardWriter{limit: maxMigrationOutputBytes}
	stdoutDone := make(chan struct{})
	stderrDone := make(chan struct{})
	go func() {
		defer close(stdoutDone)
		_, _ = io.Copy(io.Discard, proc.Stdout())
	}()
	go func() {
		defer close(stderrDone)
		_, _ = io.Copy(stderrWriter, proc.Stderr())
	}()
	drainDone := make(chan struct{})
	go func() {
		<-stdoutDone
		<-stderrDone
		close(drainDone)
	}()

	// Track direct child exit WITHOUT reaping so p.pid stays pinned and the
	// Windows Job Object handle stays open through pipe drain and any
	// cancel/grace teardown of surviving grandchildren.
	childExitDone := make(chan struct{})
	go func() {
		defer close(childExitDone)
		proc.waitForExitWhilePinned()
	}()

	select {
	case <-drainDone:
		<-childExitDone
	case <-childExitDone:
		drainTimer := time.NewTimer(migrationPipeDrainGrace)
		select {
		case <-drainDone:
			drainTimer.Stop()
		case <-ctx.Done():
			drainTimer.Stop()
			_ = proc.Terminate()
		case <-drainTimer.C:
			_ = proc.Terminate()
		}
	case <-ctx.Done():
		_ = proc.Terminate()
		<-childExitDone
	}

	// Ensure pipe readers finish before proc.Wait() closes pipe descriptors.
	closeTimer := time.NewTimer(migrationCloseDrainGrace)
	select {
	case <-drainDone:
		closeTimer.Stop()
	case <-closeTimer.C:
		_ = proc.Terminate()
		reapDrain := time.NewTimer(migrationCloseDrainGrace)
		select {
		case <-drainDone:
		case <-reapDrain.C:
		}
		reapDrain.Stop()
	}

	waitErr := proc.Wait()
	termErr := proc.TerminateErr()
	scrubbedStderr := strings.TrimSpace(jobserver.ScrubToken(stderrWriter.String()))

	return scrubbedStderr, migrationProcessError(ctx, waitErr, termErr, scrubbedStderr)
}

func migrationProcessError(ctx context.Context, waitErr, termErr error, scrubbedStderr string) error {
	if ctx.Err() != nil {
		if termErr != nil {
			return fmt.Errorf("python command migration %w (terminate process tree: %v)", ctx.Err(), termErr)
		}
		return fmt.Errorf("python command migration %w", ctx.Err())
	}
	if termErr != nil {
		return fmt.Errorf("python command migration failed to terminate process tree: %w", errors.Join(termErr, waitErr))
	}
	if waitErr != nil {
		detail := scrubbedStderr
		if len(detail) > 256 {
			detail = detail[:256]
		}
		if detail != "" {
			return fmt.Errorf("python command migration failed: %s", detail)
		}
		return fmt.Errorf("python command migration failed: %w", waitErr)
	}
	return nil
}

func readRegularFileSync(path string, allowSymlink bool, maxBytes int64) ([]byte, error) {
	var id confined.ObjectID
	if allowSymlink {
		info, err := os.Stat(path)
		if err != nil {
			return nil, err
		}
		if !info.Mode().IsRegular() || info.Size() > maxBytes {
			return nil, errNotRegularMigrationFile
		}
	} else {
		meta, err := confined.StatPath(path, false)
		if err != nil {
			return nil, err
		}
		id = meta.ObjectID()
		if !meta.IsRegular || !id.Valid() || meta.Size > maxBytes {
			return nil, errNotRegularMigrationFile
		}
	}
	f, err := openRegularFileReadOnly(path, allowSymlink)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !fi.Mode().IsRegular() || fi.Size() > maxBytes {
		return nil, errNotRegularMigrationFile
	}
	if !allowSymlink {
		meta, err := confined.FileHandleMeta(f)
		if err != nil || meta.ObjectID() != id {
			return nil, errNotRegularMigrationFile
		}
	}
	raw, err := io.ReadAll(io.LimitReader(f, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(raw)) > maxBytes {
		return nil, errNotRegularMigrationFile
	}
	return raw, nil
}

// readMarkerSync resolves the marker's folder once, then opens that path from the
// drive root without following links, so a link swapped in for a parent can't
// redirect the read. The marker itself is never followed.
func readMarkerSync(path string) ([]byte, error) {
	root, err := migrationCanonicalRoot(filepath.Dir(path))
	if errors.Is(err, confined.ErrOutsideRoot) {
		return nil, os.ErrNotExist // Not a folder, so it holds no marker.
	}
	if err != nil {
		return nil, err
	}
	name := filepath.Base(path)
	// Before opening it: reading an online-only file would download it.
	meta, err := confined.StatInDirNoFollow(root, name)
	if errors.Is(err, confined.ErrOutsideRoot) {
		// Windows can't open network folders component by component.
		return readRegularFileSync(filepath.Join(root, name), false, maxMigrationMarkerBytes)
	}
	if err != nil {
		return nil, err
	}
	if meta.IsOnlineOnly {
		return nil, confined.ErrOnlineOnly
	}
	var raw []byte
	err = dataless.WithoutMaterialization(func() error {
		f, _, err := confined.OpenRegularInDirNoFollow(root, name, false)
		if err != nil {
			return err
		}
		defer f.Close()
		raw, err = io.ReadAll(io.LimitReader(f, maxMigrationMarkerBytes+1))
		return err
	})
	if err != nil {
		return nil, err
	}
	if len(raw) > maxMigrationMarkerBytes {
		return nil, errNotRegularMigrationFile
	}
	return raw, nil
}

func readRegularFileBounded(ctx context.Context, path string, allowSymlink bool, maxBytes int64) ([]byte, error) {
	readFn := migrationReadRegularFile
	return readBounded(ctx, func() ([]byte, error) { return readFn(path, allowSymlink, maxBytes) })
}

func readBounded(ctx context.Context, read func() ([]byte, error)) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	type readResult struct {
		data []byte
		err  error
	}
	ch := make(chan readResult, 1)
	go func() {
		data, err := read()
		ch <- readResult{data: data, err: err}
	}()
	select {
	case res := <-ch:
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return res.data, res.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func isMigrationMarkerCurrent(ctx context.Context, markerPath string, requiredRoots []string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	markerDir := filepath.Dir(markerPath)
	if pathExists(filepath.Join(markerDir, MigrationInProgressFilename)) ||
		pathExists(filepath.Join(markerDir, MigrationDigestJournalFilename)) {
		return false, nil
	}

	raw, err := readMarker(ctx, markerPath)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return false, ctxErr
		}
		return false, nil
	}
	var doc migrationMarkerDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		return false, nil
	}
	if doc.Schema != MigrationMarkerSchema || doc.Version != ExpectedMigrationVersion {
		return false, nil
	}

	for _, missing := range doc.MissingRoots {
		if err := ctx.Err(); err != nil {
			return false, err
		}
		trimmed := strings.TrimSpace(missing)
		if trimmed == "" || isNetworkRootPath(trimmed) {
			continue
		}
		expanded := expandUserPath(trimmed)
		if _, serr := os.Stat(expanded); !errors.Is(serr, os.ErrNotExist) {
			return false, nil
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
		if err := ctx.Err(); err != nil {
			return false, err
		}
		anchored, err := anchorLocalRoot(root)
		if err != nil {
			return false, nil
		}
		expected := anchored
		if recorded, ok := checkedTargets[normMigrationPathKey(anchored)]; ok {
			expected = recorded
		}
		expectedKey := normMigrationPathKey(expected)
		if _, ok := migratedSet[expectedKey]; !ok {
			return false, nil
		}
		if _, pending := pendingRepairRoots[expectedKey]; pending {
			return false, nil
		}
		actual, err := filepath.EvalSymlinks(anchored)
		if err != nil {
			return false, nil
		}
		if normMigrationPathKey(actual) != expectedKey {
			return false, nil
		}
	}
	return true, nil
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
			if hook := migrationAfterDirEntry; hook != nil {
				hook(ctx, filepath.Join(dir, entry.Name()))
				if err := ctx.Err(); err != nil {
					return false, nil, err
				}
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

// ExtractMigrationPathsFromDoc extracts migration target roots and excluded
// directories from a parsed config document, supporting all Python CONFIG_ALIASES
// from src/wgsextract_cli/core/config.py.
func ExtractMigrationPathsFromDoc(doc map[string]any) (roots []string, excludes []string) {
	if len(doc) == 0 {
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
				roots = append(roots, strings.TrimSpace(typed))
			}
		case []any:
			for _, item := range typed {
				if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
					roots = append(roots, strings.TrimSpace(s))
				}
			}
		case []string:
			for _, s := range typed {
				if strings.TrimSpace(s) != "" {
					roots = append(roots, strings.TrimSpace(s))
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

// readMigrationConfig extracts target roots and excluded directories from config.toml,
// supporting all Python CONFIG_ALIASES from src/wgsextract_cli/core/config.py.
// Symlinks and non-regular files (such as FIFOs, sockets, or devices) are rejected before open.
// usable reports whether configPath was read as a regular file and may be forwarded via --config.
func readMigrationConfig(ctx context.Context, configPath string) (roots []string, excludes []string, usable bool, err error) {
	if err := ctx.Err(); err != nil {
		return nil, nil, false, err
	}
	if configPath == "" {
		return nil, nil, false, nil
	}
	raw, err := readRegularFileBounded(ctx, configPath, false, maxMigrationConfigBytes)
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return nil, nil, false, ctxErr
		}
		return nil, nil, false, nil
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil {
		return nil, nil, false, nil
	}
	if doc == nil {
		return nil, nil, true, nil
	}
	roots, excludes = ExtractMigrationPathsFromDoc(doc)
	return roots, excludes, true, nil
}

func collectLocalExcludeFlags(raw []string) []string {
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
		out = append(out, filepath.Clean(expanded))
	}
	return dedupePaths(out)
}

func resolveExcludedPaths(ctx context.Context, raw []string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(raw) == 0 {
		return nil, nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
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
	return dedupePaths(out), nil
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

func filterExcludedRoots(ctx context.Context, roots, excludedRoots []string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(roots) == 0 || len(excludedRoots) == 0 {
		return roots, nil
	}
	out := make([]string, 0, len(roots))
	for _, root := range roots {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if isPathExcluded(root, excludedRoots) {
			continue
		}
		out = append(out, root)
	}
	return out, nil
}

func collectExistingStateManifests(ctx context.Context, stateDir string, excludedRoots []string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var out []string
	for _, name := range []string{"last-run.json", "last-failed-run.json"} {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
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
	return out, nil
}

func collectExistingLocalRoots(ctx context.Context, raw []string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(raw) == 0 {
		return nil, nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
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
	return dedupePaths(out), nil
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

func dirOrNearestAncestorWritable(ctx context.Context, dir string) (bool, error) {
	cur := filepath.Clean(dir)
	for {
		if err := ctx.Err(); err != nil {
			return false, err
		}
		info, err := os.Stat(cur)
		if err == nil {
			if !info.IsDir() {
				return false, nil
			}
			return dirEffectiveWritable(cur), nil
		}
		if !errors.Is(err, os.ErrNotExist) {
			return false, nil
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return false, nil
		}
		cur = parent
	}
}
