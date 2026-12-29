package server

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// classicToolsListMaxEntries bounds the cached `tools list` outputs: one per distinct
// command environment, which in practice is one per bundle load.
const classicToolsListMaxEntries = 4

// classicToolsListKey covers everything that can change the output of Classic's
// `wgsextract --json tools list` data source.
type classicToolsListKey struct {
	// Tools holds the workspace generation, this cache's invalidation epoch, the stamps
	// of the tool folders the New UI probe watches and the PATH folders.
	Tools     toolsCacheKey
	BundleGen int64
	// Command hashes the bundle, the script, its arguments and every environment value
	// the data source run passes to the CLI.
	Command [32]byte
	// ConfigFiles hashes metadata and contents of config.toml files the CLI may read.
	ConfigFiles [32]byte
}

// A slot owns both the CLI flight and its storage walk. Closing ready publishes
// stdout to both transforms; only the table needs to wait for storage.done.
type classicToolsListEntry struct {
	ctx        context.Context
	cancel     context.CancelFunc
	ready      chan struct{}
	sourcePath string
	stdout     string
	err        error
	storage    *toolsStorageWalk
}

type toolsStorageWalk struct {
	done  chan struct{}
	value string
	ok    bool
}

type classicToolsListCache struct {
	mu      sync.Mutex
	ctx     context.Context
	epoch   uint64
	entries map[classicToolsListKey]*classicToolsListEntry
	order   []classicToolsListKey
	// Cancelled work may still be unwinding, so bound actual runs and walks
	// independently of the number of slots retained by the cache.
	workers     chan struct{}
	walkStorage func(context.Context, []byte) (string, error)
}

func newClassicToolsListCache(ctx context.Context) *classicToolsListCache {
	return &classicToolsListCache{
		ctx:         ctx,
		entries:     make(map[classicToolsListKey]*classicToolsListEntry),
		workers:     make(chan struct{}, classicToolsListMaxEntries),
		walkStorage: classic.ToolsListStorage,
	}
}

func (c *classicToolsListCache) invalidate() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.epoch++
	for _, entry := range c.entries {
		entry.cancel()
	}
	clear(c.entries)
	c.order = c.order[:0]
}

func (c *classicToolsListCache) removeLocked(key classicToolsListKey) {
	c.entries[key].cancel()
	delete(c.entries, key)
	i := slices.Index(c.order, key)
	c.order = slices.Delete(c.order, i, i+1)
}

// classicToolsListRun runs the CLI once. cacheable is false for output the tools transforms
// can't read, so the caller reports the transform's own error and the next load runs again.
type classicToolsListRun func(context.Context) (sourcePath, stdout string, cacheable bool, err error)

// Refresh bypasses completed output, but overlapping requests (including
// refreshes) join a run already in progress. Only a slot's owner cancels it.
func (c *classicToolsListCache) get(
	ctx context.Context,
	owner *workspaceLease,
	keyFn func(epoch uint64) classicToolsListKey,
	refresh bool,
	needStorage bool,
	run classicToolsListRun,
) (*classicToolsListEntry, error) {
	producer, herr := owner.retainForWork()
	if herr != nil {
		return nil, herr
	}
	var retryStorage bool
	c.mu.Lock()
	key := keyFn(c.epoch)
	entry := c.entries[key]
	if entry != nil {
		select {
		case <-entry.ready:
			if refresh {
				c.removeLocked(key)
				entry = nil
			} else if needStorage {
				entry, retryStorage = c.retryStorageLocked(key, entry)
			}
		default: // Join the running command below.
		}
	}
	populate := entry == nil
	if populate {
		if len(c.order) == classicToolsListMaxEntries {
			c.removeLocked(c.order[0])
		}
		workCtx, cancel := context.WithCancel(c.ctx)
		entry = &classicToolsListEntry{ctx: workCtx, cancel: cancel, ready: make(chan struct{})}
		c.entries[key] = entry
		c.order = append(c.order, key)
	}
	c.mu.Unlock()
	// Only producers keep the extra lease beyond the cache lookup. Storage
	// retries can outlive the waiter just like the initial command and walk.
	if populate || retryStorage {
		go func() {
			defer producer.Release()
			if populate {
				c.populate(key, entry, run)
			} else {
				c.measureStorage(entry)
			}
		}()
	} else {
		producer.Release()
	}
	select {
	case <-entry.ready:
		if entry.err != nil {
			return nil, entry.err
		}
		return entry, nil
	case <-ctx.Done():
		return nil, &auth.HTTPError{Status: 503, Message: "Request cancelled.", Code: "cancelled"}
	}
}

func (c *classicToolsListCache) acquire(ctx context.Context) bool {
	select {
	case c.workers <- struct{}{}:
		if ctx.Err() == nil {
			return true
		}
		<-c.workers
	case <-ctx.Done():
	}
	return false
}

func (c *classicToolsListCache) populate(key classicToolsListKey, entry *classicToolsListEntry, run classicToolsListRun) {
	var cacheable bool
	if c.acquire(entry.ctx) {
		entry.sourcePath, entry.stdout, cacheable, entry.err = run(entry.ctx)
		<-c.workers
	}
	c.mu.Lock()
	if entry.ctx.Err() != nil {
		entry.err = &auth.HTTPError{Status: 503, Message: "Request cancelled.", Code: "cancelled"}
	}
	if entry.err != nil || !cacheable {
		if c.entries[key] == entry {
			c.removeLocked(key)
		}
	} else {
		entry.storage = &toolsStorageWalk{done: make(chan struct{})}
	}
	close(entry.ready)
	c.mu.Unlock()
	if entry.storage != nil {
		c.measureStorage(entry)
	}
}

// Keep a failed walk's best-effort value only for callers already using it.
// Give the next storage consumer a fresh walk without re-running the command.
func (c *classicToolsListCache) retryStorageLocked(key classicToolsListKey, entry *classicToolsListEntry) (*classicToolsListEntry, bool) {
	select {
	case <-entry.storage.done:
		if !entry.storage.ok {
			retry := *entry
			retry.storage = &toolsStorageWalk{done: make(chan struct{})}
			c.entries[key] = &retry
			return &retry, true
		}
	default:
	}
	return entry, false
}

func (c *classicToolsListCache) measureStorage(entry *classicToolsListEntry) {
	w := entry.storage
	defer close(w.done)
	if !c.acquire(entry.ctx) {
		return
	}
	defer func() { <-c.workers }()
	defer func() {
		if recover() != nil {
			w.ok = false
		}
	}()
	value, err := c.walkStorage(entry.ctx, []byte(entry.stdout))
	w.value, w.ok = value, err == nil && entry.ctx.Err() == nil
}

func (entry *classicToolsListEntry) toolsStorage(ctx context.Context) classic.ToolsStorageFunc {
	return func([]map[string]any) string {
		select {
		case <-entry.storage.done:
			return entry.storage.value
		case <-ctx.Done():
			return ""
		}
	}
}

// isClassicToolsListSource reports whether spec is the bundle's `wgsextract --json tools list`
// data source read by the tools.mjs transforms, whose output the Classic cache may share.
func isClassicToolsListSource(spec *runner.DataSourceSpec) bool {
	if spec == nil || !isWgsextractWrapperPath(spec.Path) || spec.Transform == nil {
		return false
	}
	if strings.TrimPrefix(strings.ReplaceAll(strings.TrimSpace(spec.Transform.Module), "\\", "/"), "./") != "transforms/tools.mjs" {
		return false
	}
	if spec.Transform.Export != "items" && spec.Transform.Export != "toolStatus" {
		return false
	}
	return slices.Equal(spec.Arguments, []string{"--json", "tools", "list"}) &&
		len(spec.OptionalArguments) == 0 && len(spec.Environment) == 0 && spec.WorkingDirectory == ""
}

// classicToolsListCommandHash hashes what the data source run passes to the CLI.
func (s *Server) classicToolsListCommandHash(bundleRoot string, spec *runner.DataSourceSpec, cmdCtx runner.CommandContext, extraEnv map[string]string) [32]byte {
	timeout := runner.DefaultDataSourceTimeout()
	if spec.TimeoutSeconds > 0 {
		timeout = time.Duration(spec.TimeoutSeconds * float64(time.Second))
	}
	encoded, _ := json.Marshal(struct {
		Timeout          time.Duration
		BundleRoot       string
		Path             string
		Arguments        []string
		FieldValues      map[string]any
		ConfigValues     map[string]any
		ExtraEnv         map[string]string
		UsersWorkspace   string
		AppData          string
		PythonExecutable string
		ConfigPathEnv    string
		AppDirEnv        string
	}{
		Timeout:          timeout,
		BundleRoot:       bundleRoot,
		Path:             spec.Path,
		Arguments:        spec.Arguments,
		FieldValues:      cmdCtx.FieldValues,
		ConfigValues:     cmdCtx.ConfigValues,
		ExtraEnv:         extraEnv,
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppData:          s.cfg.AppSupportDir,
		PythonExecutable: s.cfg.PythonExecutable,
		ConfigPathEnv:    os.Getenv("WGSEXTRACT_GUI_CONFIG_PATH"),
		AppDirEnv:        os.Getenv("WGSEXTRACT_APP_DIR"),
	})
	return sha256.Sum256(encoded)
}

// classicToolsListConfigStamp hashes metadata and content of each config.toml the CLI may read:
// the wrapper's (the configured path, else the users workspace's) and the daemon's layers.
func (s *Server) classicToolsListConfigStamp(bundleRoot string, extraEnv map[string]string) [32]byte {
	ws := s.activeWorkspaceDir()
	configPath, _ := s.classicDataSourceConfigPath(bundleRoot, bundleRoot, ws)
	paths := []string{configPath, s.activeConfigFilePath()}
	// The configured Python runs in the bundle. The shipped environment
	// wrappers also change into the Pixi app before starting the CLI.
	if override := strings.TrimSpace(os.Getenv("WGSEXTRACT_GUI_CONFIG_PATH")); override != "" && !filepath.IsAbs(override) {
		appDir := extraEnv["WGSEXTRACT_APP_DIR"]
		if appDir == "" {
			appDir = os.Getenv("WGSEXTRACT_APP_DIR")
		}
		if appDir == "" {
			appData := runner.BundleEnvironment(bundleRoot, ws, s.cfg.AppSupportDir)["WGSEXTRACT_GUI_APP_DATA"]
			appDir = filepath.Join(appData, "runtime", "wgsextract-cli", "app")
		}
		if !filepath.IsAbs(appDir) {
			appDir = filepath.Join(bundleRoot, appDir)
		}
		wrapperPath, _ := s.classicDataSourceConfigPath(bundleRoot, appDir, ws)
		paths = append(paths, wrapperPath)
	}
	if ws != "" {
		paths = append(paths, filepath.Join(ws, "config.toml"))
	} else {
		paths = append(paths, filepath.Join(bundleRoot, "config.toml"))
	}
	paths = append(paths, s.effectiveConfigLayerPathsFor("")...)
	h := sha256.New()
	for _, p := range paths {
		writeStampToHash(h, contentPathStamp(p))
	}
	var sum [32]byte
	copy(sum[:], h.Sum(nil))
	return sum
}

// classicToolsListPayload serves a tools.mjs data source from the shared `tools list` output,
// running the CLI only when no current output is cached or refresh is set.
func (s *Server) classicToolsListPayload(
	ctx context.Context,
	snap bundleSnapshot,
	spec *runner.DataSourceSpec,
	cmdCtx runner.CommandContext,
	refresh bool,
) (map[string]any, error) {
	extraEnv := s.classicCLIExtraEnv(ctx, nil)
	owner, err := s.acquireWorkspace()
	if err != nil {
		return nil, workspaceUnavailable()
	}
	defer owner.Release()
	generation := owner.mustSnapshot().generation
	commandHash := s.classicToolsListCommandHash(snap.bundleRoot, spec, cmdCtx, extraEnv)
	keyFn := func(epoch uint64) classicToolsListKey {
		return classicToolsListKey{
			Tools:       computeToolsCacheKey(generation, epoch, false, s.currentToolsWatchedPaths()),
			BundleGen:   snap.generation,
			Command:     commandHash,
			ConfigFiles: s.classicToolsListConfigStamp(snap.bundleRoot, extraEnv),
		}
	}
	needStorage := spec.Transform.Export == "items"
	entry, err := s.classicToolsList.get(ctx, owner, keyFn, refresh, needStorage, func(workCtx context.Context) (string, string, bool, error) {
		// The run outlives a request that stops waiting for it, but not the bundle.
		runCtx, cancel := context.WithCancel(workCtx)
		defer cancel()
		release, herr := s.admitBundleRun(snap.generation, "", nil, cancel)
		if herr != nil {
			return "", "", false, herr
		}
		defer release()
		sourcePath, stdout, err := s.runClassicToolsListCommand(runCtx, snap, spec, cmdCtx, extraEnv)
		if err != nil {
			return "", "", false, err
		}
		return sourcePath, stdout, classic.CheckToolsList([]byte(stdout)) == nil, nil
	})
	if err != nil {
		return nil, err
	}
	return classic.ApplyTransformWithToolsStorage(entry.sourcePath, spec.Transform.Module, spec.Transform.Export, []byte(entry.stdout), entry.toolsStorage(ctx))
}

// runClassicToolsListCommand runs the data source as handleDataSource does, including the
// configured-Python fallback when the bundle's runtime needs setup.
func (s *Server) runClassicToolsListCommand(
	ctx context.Context,
	snap bundleSnapshot,
	spec *runner.DataSourceSpec,
	cmdCtx runner.CommandContext,
	extraEnv map[string]string,
) (string, string, error) {
	sourcePath, stdout, _, err := runner.RunDataSourceScript(ctx, spec, cmdCtx, snap.bundleRoot, s.pm, runner.DataSourceOptions{
		Manifest:         snap.manifest,
		UsersWorkspace:   s.activeWorkspaceDir(),
		AppDataDir:       s.cfg.AppSupportDir,
		ExtraEnv:         extraEnv,
		IsOnlineOnlyPath: s.cfg.IsOnlineOnlyPath,
	})
	if err == nil {
		return sourcePath, stdout, nil
	}
	var dsErr *runner.DataSourceProcessError
	if errors.As(err, &dsErr) && dsErr.Diagnostic.Code == "setup-required" {
		if fallbackStdout, handled, ferr := s.runDataSourceScriptWithConfiguredPython(ctx, spec, cmdCtx, snap.bundleRoot, snap.manifest); handled {
			return spec.Path, fallbackStdout, ferr
		}
	}
	return "", "", err
}

func (s *Server) invalidateClassicToolsListCache() {
	if s.classicToolsList != nil {
		s.classicToolsList.invalidate()
	}
}
