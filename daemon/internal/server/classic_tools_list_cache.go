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
	// ConfigFiles hashes the stamps of the config.toml files the CLI may read.
	ConfigFiles [32]byte
}

// classicToolsListEntry is one `tools list` output shared by the Classic Tools table and
// the variant-caller matrix.
type classicToolsListEntry struct {
	sourcePath string
	stdout     string
}

type classicToolsListFlight struct {
	done  chan struct{}
	entry *classicToolsListEntry
	err   error
}

// classicToolsListCache single-flights and keeps the stdout of Classic's
// `wgsextract --json tools list` data source runs. invalidateToolsCache clears it with the
// New UI probe cache: tool installs, setup, Classic action runs and workspace switches.
type classicToolsListCache struct {
	mu      sync.Mutex
	epoch   uint64
	entries map[classicToolsListKey]*classicToolsListEntry
	order   []classicToolsListKey
	flights map[classicToolsListKey]*classicToolsListFlight
}

func newClassicToolsListCache() *classicToolsListCache {
	return &classicToolsListCache{
		entries: make(map[classicToolsListKey]*classicToolsListEntry),
		flights: make(map[classicToolsListKey]*classicToolsListFlight),
	}
}

func (c *classicToolsListCache) invalidate() {
	c.mu.Lock()
	c.epoch++
	clear(c.entries)
	c.order = c.order[:0]
	clear(c.flights)
	c.mu.Unlock()
}

// classicToolsListRun runs the CLI once. cacheable is false for output the tools transforms
// can't read, so the caller reports the transform's own error and the next load runs again.
type classicToolsListRun func() (sourcePath, stdout string, cacheable bool, err error)

// get returns the cached output for the key keyFn builds, joins a run under way for it,
// or starts one (always, when refresh is set). Only a run that finished under the same
// epoch and is still the newest for its key is kept.
func (c *classicToolsListCache) get(
	ctx context.Context,
	keyFn func(epoch uint64) classicToolsListKey,
	refresh bool,
	run classicToolsListRun,
) (*classicToolsListEntry, error) {
	c.mu.Lock()
	epoch := c.epoch
	key := keyFn(epoch)
	if !refresh {
		if entry := c.entries[key]; entry != nil {
			c.mu.Unlock()
			return entry, nil
		}
		if fl := c.flights[key]; fl != nil {
			c.mu.Unlock()
			return waitClassicToolsListFlight(ctx, fl)
		}
	}
	fl := &classicToolsListFlight{done: make(chan struct{})}
	c.flights[key] = fl
	c.mu.Unlock()

	go func() {
		defer close(fl.done)
		sourcePath, stdout, cacheable, err := run()
		fl.err = err
		if err != nil {
			c.mu.Lock()
			if c.flights[key] == fl {
				delete(c.flights, key)
			}
			c.mu.Unlock()
			return
		}
		entry := &classicToolsListEntry{sourcePath: sourcePath, stdout: stdout}
		fl.entry = entry
		c.mu.Lock()
		if c.flights[key] == fl {
			delete(c.flights, key)
			if cacheable && c.epoch == epoch {
				c.store(key, entry)
			}
		}
		c.mu.Unlock()
	}()
	return waitClassicToolsListFlight(ctx, fl)
}

func (c *classicToolsListCache) store(key classicToolsListKey, entry *classicToolsListEntry) {
	if _, exists := c.entries[key]; !exists {
		c.order = append(c.order, key)
	}
	c.entries[key] = entry
	for len(c.order) > classicToolsListMaxEntries {
		delete(c.entries, c.order[0])
		c.order = c.order[1:]
	}
}

func waitClassicToolsListFlight(ctx context.Context, fl *classicToolsListFlight) (*classicToolsListEntry, error) {
	select {
	case <-fl.done:
		return fl.entry, fl.err
	case <-ctx.Done():
		return nil, &auth.HTTPError{Status: 503, Message: "Request cancelled.", Code: "cancelled"}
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
	encoded, _ := json.Marshal(struct {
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

// classicToolsListConfigStamp hashes the stamps of every config.toml the CLI may read:
// the wrapper's (the configured path, else the users workspace's) and the daemon's layers.
func (s *Server) classicToolsListConfigStamp(bundleRoot string) [32]byte {
	paths := []string{os.Getenv("WGSEXTRACT_GUI_CONFIG_PATH"), s.activeConfigFilePath()}
	if ws := s.activeWorkspaceDir(); ws != "" {
		paths = append(paths, filepath.Join(ws, "config.toml"))
	} else {
		paths = append(paths, filepath.Join(bundleRoot, "config.toml"))
	}
	paths = append(paths, s.effectiveConfigLayerPathsFor("")...)
	h := sha256.New()
	for _, p := range paths {
		writeStampToHash(h, statPathStamp(p))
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
	ws := s.snapshotWorkspace()
	commandHash := s.classicToolsListCommandHash(snap.bundleRoot, spec, cmdCtx, extraEnv)
	keyFn := func(epoch uint64) classicToolsListKey {
		return classicToolsListKey{
			Tools:       computeToolsCacheKey(ws.generation, epoch, false, s.currentToolsWatchedPaths()),
			BundleGen:   snap.generation,
			Command:     commandHash,
			ConfigFiles: s.classicToolsListConfigStamp(snap.bundleRoot),
		}
	}
	entry, err := s.classicToolsList.get(ctx, keyFn, refresh, func() (string, string, bool, error) {
		// The run outlives a request that stops waiting for it, but not the bundle.
		runCtx, cancel := context.WithCancel(s.serverCtx)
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
	return classic.ApplyTransform(entry.sourcePath, spec.Transform.Module, spec.Transform.Export, []byte(entry.stdout))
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
