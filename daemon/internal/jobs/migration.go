package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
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

	// DefaultMigrationTimeout bounds a single startup migration invocation.
	DefaultMigrationTimeout = 30 * time.Second

	maxMigrationMarkerBytes = 10 << 20 // 10 MiB
	maxMigrationOutputBytes = 64 << 10 // 64 KiB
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
	// JobsDir is the resolved persistent jobs directory (e.g. <workspace>/server/jobs).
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
}

type migrationMarkerDoc struct {
	Schema             string            `json:"schema"`
	Version            int               `json:"version"`
	MigratedRoots      []string          `json:"migrated_roots"`
	MissingRoots       []string          `json:"missing_roots"`
	CheckedRootTargets map[string]string `json:"checked_root_targets"`
}

// ResolveMigrationStateDir returns the isolated directory where command-migration.json
// should live for this daemon instance (never inside jobsDir itself, and never sharing
// an unrelated workspace's state directory).
func ResolveMigrationStateDir(jobsDir, workspaceDir, appSupportDir string) string {
	cleanedJobs := cleanNonEmptyPath(jobsDir)
	if cleanedJobs != "" && filepath.Base(cleanedJobs) == "jobs" {
		return filepath.Dir(cleanedJobs)
	}
	if ws := cleanNonEmptyPath(workspaceDir); ws != "" {
		return filepath.Join(ws, "server")
	}
	if sup := cleanNonEmptyPath(appSupportDir); sup != "" {
		return filepath.Join(sup, "server")
	}
	if cleanedJobs != "" {
		return filepath.Dir(cleanedJobs)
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

	extraRoots := collectExistingLocalRoots(opts.ExtraRoots)
	configRoots := collectExistingLocalRoots(readMigrationConfigRoots(configPath))

	jobsExists := isExistingDir(jobsDir)
	wsExists := workspaceDir != "" && isExistingDir(workspaceDir)
	if !jobsExists && !wsExists && len(extraRoots) == 0 && len(configRoots) == 0 {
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

	requiredRoots := make([]string, 0, 2+len(extraRoots)+len(configRoots))
	if jobsExists {
		requiredRoots = append(requiredRoots, jobsDir)
	}
	if wsExists {
		requiredRoots = append(requiredRoots, workspaceDir)
	}
	requiredRoots = append(requiredRoots, extraRoots...)
	requiredRoots = append(requiredRoots, configRoots...)
	requiredRoots = dedupePaths(requiredRoots)

	inProgressPath := filepath.Join(stateDir, MigrationInProgressFilename)
	digestJournalPath := filepath.Join(stateDir, MigrationDigestJournalFilename)
	hasPendingRecovery := pathExists(inProgressPath) || pathExists(digestJournalPath)

	if !hasPendingRecovery {
		markerCandidates := []string{filepath.Join(stateDir, MigrationMarkerFilename)}
		if filepath.Base(stateDir) == "server" {
			parentMarker := filepath.Join(filepath.Dir(stateDir), MigrationMarkerFilename)
			if parentMarker != markerCandidates[0] {
				markerCandidates = append(markerCandidates, parentMarker)
			}
		}
		for _, candidate := range markerCandidates {
			if isMigrationMarkerCurrent(candidate, requiredRoots) {
				out.Skipped = "marker_current"
				return out, nil
			}
		}

		if !hasMigratableCandidates(jobsDir, stateDir, workspaceDir, extraRoots, configRoots) {
			out.Skipped = "no_candidates"
			return out, nil
		}
	}

	args := []string{
		"-m", CommandMigrationModule,
		"--state-dir", stateDir,
		"--jobs-dir", jobsDir,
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

	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = DefaultMigrationTimeout
	}
	if ctx == nil {
		ctx = context.Background()
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	out.RanPython = true
	if opts.RunPython != nil {
		if err := opts.RunPython(runCtx, args); err != nil {
			return out, err
		}
		return out, nil
	}
	if err := runCommandMigrationPython(runCtx, opts, args); err != nil {
		return out, err
	}
	return out, nil
}

func runCommandMigrationPython(ctx context.Context, opts StartupMigrationOptions, args []string) error {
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
		return fmt.Errorf("resolve python executable %q: %w", executable, err)
	}

	cmd := exec.Command(resolved.Executable, resolved.Args...)
	cmd.Env = pythonBridgeEnvWithDir(effectiveEnv, resolved.Executable, "")
	runner.ConfigureProcessGroup(cmd, false)

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return fmt.Errorf("create migration stdout pipe: %w", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return fmt.Errorf("create migration stderr pipe: %w", err)
	}

	if err := cmd.Start(); err != nil {
		return fmt.Errorf("start python command migration: %w", err)
	}

	watchDone := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			if cmd.Process != nil {
				termCtx, termCancel := context.WithTimeout(context.Background(), 2*time.Second)
				_ = runner.TerminateProcessTree(termCtx, cmd.Process.Pid, 500*time.Millisecond)
				termCancel()
			}
		case <-watchDone:
		}
	}()

	var (
		stderrBuf []byte
		errCh     = make(chan struct{})
	)
	go func() {
		defer close(errCh)
		stderrBuf, _ = io.ReadAll(io.LimitReader(stderrPipe, maxMigrationOutputBytes))
	}()
	_, _ = io.Copy(io.Discard, io.LimitReader(stdoutPipe, maxMigrationOutputBytes))
	<-errCh
	waitErr := cmd.Wait()
	close(watchDone)

	if ctx.Err() != nil {
		return fmt.Errorf("python command migration %w", ctx.Err())
	}
	if waitErr != nil {
		detail := strings.TrimSpace(jobserver.ScrubToken(string(stderrBuf)))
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

	for _, root := range requiredRoots {
		anchored, err := anchorLocalRoot(root)
		if err != nil {
			return false
		}
		expected := anchored
		if recorded, ok := checkedTargets[normMigrationPathKey(anchored)]; ok {
			expected = recorded
		}
		if _, ok := migratedSet[normMigrationPathKey(expected)]; !ok {
			return false
		}
		actual, err := filepath.EvalSymlinks(anchored)
		if err != nil {
			return false
		}
		if normMigrationPathKey(actual) != normMigrationPathKey(expected) {
			return false
		}
	}
	return true
}

func hasMigratableCandidates(jobsDir, stateDir, workspaceDir string, extraRoots, configRoots []string) bool {
	if dirHasJSONFiles(jobsDir) {
		return true
	}
	if pathExists(filepath.Join(stateDir, "last-run.json")) ||
		pathExists(filepath.Join(stateDir, "last-failed-run.json")) {
		return true
	}
	if workspaceDir != "" && rootHasMigratableCandidates(workspaceDir, jobsDir, stateDir) {
		return true
	}
	for _, root := range extraRoots {
		if rootHasMigratableCandidates(root, jobsDir, stateDir) {
			return true
		}
	}
	for _, root := range configRoots {
		if rootHasMigratableCandidates(root, jobsDir, stateDir) {
			return true
		}
	}
	return false
}

func dirHasJSONFiles(dir string) bool {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return false
	}
	for _, entry := range entries {
		name := entry.Name()
		lower := strings.ToLower(name)
		if strings.HasSuffix(lower, ".json") && !strings.HasPrefix(lower, "command-migration.") {
			return true
		}
	}
	return false
}

func rootHasMigratableCandidates(root, jobsDir, stateDir string) bool {
	entries, err := os.ReadDir(root)
	if err != nil {
		return false
	}
	resolvedJobs := resolvedPathKeyOrEmpty(jobsDir)
	resolvedState := resolvedPathKeyOrEmpty(stateDir)
	for _, entry := range entries {
		name := entry.Name()
		lower := strings.ToLower(name)
		if entry.IsDir() {
			if _, skip := migrationSkipDirNames[name]; skip {
				continue
			}
			child := filepath.Join(root, name)
			childKey := resolvedPathKeyOrEmpty(child)
			if resolvedJobs != "" && childKey == resolvedJobs {
				continue
			}
			if resolvedState != "" && childKey == resolvedState {
				if stateDirHasExtraCandidates(child, resolvedJobs) {
					return true
				}
				continue
			}
			if dirHasAnyEntry(child) {
				return true
			}
			continue
		}
		if name == "config.toml" || name == ".users-workspace" || name == ownerGuardFilename ||
			strings.HasPrefix(lower, "command-migration.") {
			continue
		}
		if strings.HasSuffix(lower, ".json") || name == "wgsextract-sample.toml" {
			return true
		}
	}
	return false
}

func stateDirHasExtraCandidates(stateDir, resolvedJobsKey string) bool {
	entries, err := os.ReadDir(stateDir)
	if err != nil {
		return false
	}
	for _, entry := range entries {
		name := entry.Name()
		lower := strings.ToLower(name)
		if entry.IsDir() {
			child := filepath.Join(stateDir, name)
			if resolvedJobsKey != "" && resolvedPathKeyOrEmpty(child) == resolvedJobsKey {
				continue
			}
			if strings.HasPrefix(name, "wgsextractd-port-") {
				continue
			}
			if dirHasAnyEntry(child) {
				return true
			}
			continue
		}
		switch lower {
		case "library.json", "server.json", "mcp.json", ownerGuardFilename:
			continue
		}
		if strings.HasPrefix(lower, "command-migration.") {
			continue
		}
		if strings.HasSuffix(lower, ".json") {
			return true
		}
	}
	return false
}

func dirHasAnyEntry(dir string) bool {
	f, err := os.Open(dir)
	if err != nil {
		return false
	}
	defer f.Close()
	names, err := f.Readdirnames(1)
	return len(names) > 0 && (err == nil || errors.Is(err, io.EOF))
}

func readMigrationConfigRoots(configPath string) []string {
	if configPath == "" {
		return nil
	}
	raw, err := os.ReadFile(configPath)
	if err != nil {
		return nil
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil || doc == nil {
		return nil
	}
	var roots []string
	for _, key := range []string{"mygenomes_library", "output_directory"} {
		if v, ok := doc[key].(string); ok && strings.TrimSpace(v) != "" {
			roots = append(roots, v)
		}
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
	return roots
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

func normMigrationPathKey(p string) string {
	cleaned := filepath.Clean(p)
	if runtime.GOOS == "windows" {
		return strings.ToLower(cleaned)
	}
	return cleaned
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
