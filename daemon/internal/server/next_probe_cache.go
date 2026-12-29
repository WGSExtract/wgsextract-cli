package server

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

// pathStatStamp is a comparable filesystem stat fingerprint for a file or directory.
type pathStatStamp struct {
	ID          confined.ObjectID
	CtimeNS     int64
	Digest      [sha256.Size]byte
	ReadFailure uint64
	Path        string
	Exists      bool
	IsDir       bool
	Size        int64
	ModTimeNS   int64
	Mode        os.FileMode
}

func statPathStamp(path string) pathStatStamp {
	cleaned := strings.TrimSpace(path)
	if cleaned == "" {
		return pathStatStamp{}
	}
	info, err := os.Stat(cleaned)
	if err != nil {
		return pathStatStamp{Path: cleaned, Exists: false}
	}
	meta, _ := confined.StatPath(cleaned, true)
	return pathStatStamp{
		ID: meta.ObjectID(), CtimeNS: meta.CtimeNs,
		Path:      cleaned,
		Exists:    true,
		IsDir:     info.IsDir(),
		Size:      info.Size(),
		ModTimeNS: info.ModTime().UnixNano(),
		Mode:      info.Mode(),
	}
}

func writeStampToHash(h interface{ Write([]byte) (int, error) }, st pathStatStamp) {
	var buf [32]byte
	_, _ = h.Write([]byte(st.Path))
	buf[0] = 0
	if st.Exists {
		buf[1] = 1
	}
	if st.IsDir {
		buf[2] = 1
	}
	binary.LittleEndian.PutUint64(buf[4:12], uint64(st.Size))
	binary.LittleEndian.PutUint64(buf[12:20], uint64(st.ModTimeNS))
	binary.LittleEndian.PutUint32(buf[20:24], uint32(st.Mode))
	_, _ = h.Write(buf[:24])
	binary.LittleEndian.PutUint64(buf[:8], st.ID.Dev)
	binary.LittleEndian.PutUint64(buf[8:16], st.ID.Ino)
	binary.LittleEndian.PutUint64(buf[16:24], uint64(st.CtimeNS))
	binary.LittleEndian.PutUint64(buf[24:], st.ReadFailure)
	_, _ = h.Write(buf[:])
	_, _ = h.Write([]byte(st.ID.Ino128))
	_, _ = h.Write([]byte{0})
	_, _ = h.Write(st.Digest[:])
}

// --- Reference probe cache (POST /api/next/references) ---

type nextReferencesRequest struct {
	Force bool `json:"force"`
}

type referenceFoldersPayload struct {
	State         string   `json:"state"`
	CanCreate     bool     `json:"canCreate"`
	Missing       []string `json:"missing"`
	MissingLabels []string `json:"missingLabels"`
	Disk          string   `json:"disk,omitempty"`
}

type nextReferencesResponse struct {
	Status                 json.RawMessage         `json:"status"`
	Listing                json.RawMessage         `json:"listing"`
	RemovalAllowed         bool                    `json:"removalAllowed"`
	ResourceRemovalAllowed bool                    `json:"resourceRemovalAllowed"`
	DownloadsAvailable     bool                    `json:"downloadsAvailable"`
	Folders                referenceFoldersPayload `json:"folders"`
}

type referenceWatchedPaths struct {
	ConfigPath   string
	ConfigLayers []string
	RefLibDir    string
	GenomesDir   string
	AncestryDir  string
	VEPDir       string
	DownloadsDir string
	RefDir       string
	YBrowseDir   string
}

type referenceCacheKey struct {
	WorkspaceGen uint64
	Epoch        uint64
	ConfigLayers string
	RefLib       pathStatStamp
	Genomes      pathStatStamp
	Ancestry     pathStatStamp
	VEP          pathStatStamp
	Downloads    pathStatStamp
	Ref          pathStatStamp
	YBrowse      pathStatStamp
}

type referenceProbeSnapshot struct {
	StatusJSON  json.RawMessage
	ListingJSON json.RawMessage
	LibAvail    bool
	Folders     referenceFoldersPayload
	Paths       referenceWatchedPaths
}

type referenceProbeFlight struct {
	layers []string
	done   chan struct{}
	wsGen  uint64
	epoch  uint64
	snap   referenceProbeSnapshot
	herr   *auth.HTTPError
}

type referenceProbeCache struct {
	mu                sync.Mutex
	epoch             uint64
	hasSnap           bool
	key               referenceCacheKey
	snap              referenceProbeSnapshot
	flight            *referenceProbeFlight
	observedPaths     *referenceWatchedPaths
	needsConfirmation bool
}

func newReferenceProbeCache() *referenceProbeCache {
	return &referenceProbeCache{}
}

func normalizeWatchedConfigLayers(layers []string, fallbackSingle string) []string {
	raw := layers
	if len(raw) == 0 && strings.TrimSpace(fallbackSingle) != "" {
		raw = []string{fallbackSingle}
	}
	var out []string
	seen := make(map[string]struct{}, len(raw))
	for _, item := range raw {
		cleaned := strings.TrimSpace(item)
		if cleaned == "" {
			continue
		}
		if _, dup := seen[cleaned]; dup {
			continue
		}
		seen[cleaned] = struct{}{}
		out = append(out, cleaned)
	}
	return out
}

func configLayersStamp(layers []string) string {
	h := sha256.New()
	for _, layer := range layers {
		writeStampToHash(h, contentPathStamp(layer))
	}
	return string(h.Sum(nil))
}

func equalStringSlices(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func computeReferenceCacheKey(wsGen, epoch uint64, paths referenceWatchedPaths) referenceCacheKey {
	layers := normalizeWatchedConfigLayers(paths.ConfigLayers, paths.ConfigPath)
	return referenceCacheKey{
		WorkspaceGen: wsGen,
		Epoch:        epoch,
		ConfigLayers: configLayersStamp(layers),
		RefLib:       statPathStamp(paths.RefLibDir),
		Genomes:      statPathStamp(paths.GenomesDir),
		Ancestry:     statPathStamp(paths.AncestryDir),
		VEP:          statPathStamp(paths.VEPDir),
		Downloads:    statPathStamp(paths.DownloadsDir),
		Ref:          statPathStamp(paths.RefDir),
		YBrowse:      statPathStamp(paths.YBrowseDir),
	}
}

type referenceStatusPathsDoc struct {
	ReferenceLibrary struct {
		Path string `json:"path"`
	} `json:"referenceLibrary"`
	ReferenceGenomeLibrary struct {
		Path string `json:"path"`
	} `json:"referenceGenomeLibrary"`
	Ancestry struct {
		File string `json:"file"`
	} `json:"ancestry"`
	VEPCache struct {
		Path string `json:"path"`
	} `json:"vepCache"`
}

func extractReferenceWatchedPaths(configPath string, statusJSON json.RawMessage) referenceWatchedPaths {
	return extractReferenceWatchedPathsWithLayers([]string{configPath}, statusJSON)
}

func extractReferenceWatchedPathsWithLayers(configLayers []string, statusJSON json.RawMessage) referenceWatchedPaths {
	normalizedLayers := normalizeWatchedConfigLayers(configLayers, "")
	primaryCfg := ""
	if len(normalizedLayers) > 0 {
		primaryCfg = normalizedLayers[len(normalizedLayers)-1]
	}
	var doc referenceStatusPathsDoc
	_ = json.Unmarshal(statusJSON, &doc)
	refLib := strings.TrimSpace(doc.ReferenceLibrary.Path)
	genomesDir := strings.TrimSpace(doc.ReferenceGenomeLibrary.Path)
	if genomesDir == "" && refLib != "" {
		genomesDir = filepath.Join(refLib, "genomes")
	}
	ancestryDir := ""
	if ancFile := strings.TrimSpace(doc.Ancestry.File); ancFile != "" {
		ancestryDir = filepath.Dir(ancFile)
	} else if refLib != "" {
		ancestryDir = filepath.Join(refLib, "ancestry")
	}
	vepDir := strings.TrimSpace(doc.VEPCache.Path)
	if vepDir == "" && refLib != "" {
		vepDir = filepath.Join(refLib, "vep")
	}
	downloadsDir := ""
	refDir := ""
	ybrowseDir := ""
	if refLib != "" {
		downloadsDir = filepath.Join(refLib, "downloads")
		refDir = filepath.Join(refLib, "ref")
		ybrowseDir = filepath.Join(refLib, "ybrowse")
	}
	return referenceWatchedPaths{
		ConfigPath:   primaryCfg,
		ConfigLayers: normalizedLayers,
		RefLibDir:    refLib,
		GenomesDir:   genomesDir,
		AncestryDir:  ancestryDir,
		VEPDir:       vepDir,
		DownloadsDir: downloadsDir,
		RefDir:       refDir,
		YBrowseDir:   ybrowseDir,
	}
}

func (c *referenceProbeCache) invalidate() {
	c.mu.Lock()
	c.epoch++
	c.hasSnap = false
	c.flight = nil
	c.mu.Unlock()
}

func (c *referenceProbeCache) getOrProbe(
	ctx context.Context,
	owner *workspaceLease,
	configPath string,
	force bool,
	probe func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError),
) (referenceProbeSnapshot, *auth.HTTPError) {
	return c.getOrProbeLayers(ctx, owner, []string{configPath}, force, probe)
}

func (c *referenceProbeCache) getOrProbeLayers(
	ctx context.Context,
	owner *workspaceLease,
	configLayers []string,
	force bool,
	probe func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError),
) (referenceProbeSnapshot, *auth.HTTPError) {
	producer, herr := owner.retainForWork()
	if herr != nil {
		return referenceProbeSnapshot{}, herr
	}
	ws := producer.mustSnapshot()
	cleanedLayers := normalizeWatchedConfigLayers(configLayers, "")

	c.mu.Lock()
	startEpoch := c.epoch
	var cachedReturn *referenceProbeSnapshot
	snapLayers := normalizeWatchedConfigLayers(c.snap.Paths.ConfigLayers, c.snap.Paths.ConfigPath)
	if !force && c.hasSnap &&
		c.key.WorkspaceGen == ws.generation &&
		c.key.Epoch == startEpoch &&
		equalStringSlices(snapLayers, cleanedLayers) {
		curKey := computeReferenceCacheKey(ws.generation, startEpoch, c.snap.Paths)
		if curKey == c.key {
			snap := c.snap
			if !c.needsConfirmation || c.flight != nil {
				c.mu.Unlock()
				producer.Release()
				return snap, nil
			}
			cachedReturn = &snap
		}
	}
	if !force && c.flight != nil && c.flight.wsGen == ws.generation && c.flight.epoch == startEpoch && equalStringSlices(c.flight.layers, cleanedLayers) {
		fl := c.flight
		c.mu.Unlock()
		producer.Release()
		return waitReferenceFlight(ctx, fl)
	}

	// A first result discovers watch paths. Serve it immediately on the next
	// request while one background probe confirms its pre/post fingerprints.
	var preKey referenceCacheKey
	knownPaths := c.observedPaths != nil
	var prePaths referenceWatchedPaths
	if knownPaths {
		prePaths = *c.observedPaths
		preKey = computeReferenceCacheKey(ws.generation, startEpoch, *c.observedPaths)
	}
	preLayers := configLayersStamp(cleanedLayers)
	fl := &referenceProbeFlight{
		layers: cleanedLayers,
		done:   make(chan struct{}),
		wsGen:  ws.generation,
		epoch:  startEpoch,
	}
	c.flight = fl
	c.mu.Unlock()

	go func() {
		defer producer.Release()
		snap, herr := probe(ws)
		fl.snap = snap
		fl.herr = herr

		c.mu.Lock()
		isLatest := c.flight == fl
		if isLatest {
			c.flight = nil
		}
		if isLatest && c.epoch == startEpoch {
			c.hasSnap = false
			if herr == nil {
				postKey := computeReferenceCacheKey(ws.generation, startEpoch, snap.Paths)
				pathsChanged := !knownPaths || !sameReferenceWatchedPaths(prePaths, snap.Paths)
				stable := knownPaths && preKey == postKey
				c.observedPaths = &snap.Paths
				// A failed confirmation is dropped, not provisionally cached again.
				c.hasSnap = preLayers == configLayersStamp(cleanedLayers) && (stable || (pathsChanged && cachedReturn == nil))
				c.needsConfirmation = !stable
				c.key = postKey
				c.snap = snap
			}
		}
		c.mu.Unlock()
		close(fl.done)
	}()

	if cachedReturn != nil {
		return *cachedReturn, nil
	}
	return waitReferenceFlight(ctx, fl)
}

func sameReferenceWatchedPaths(a, b referenceWatchedPaths) bool {
	return equalStringSlices(normalizeWatchedConfigLayers(a.ConfigLayers, a.ConfigPath), normalizeWatchedConfigLayers(b.ConfigLayers, b.ConfigPath)) &&
		a.RefLibDir == b.RefLibDir && a.GenomesDir == b.GenomesDir && a.AncestryDir == b.AncestryDir && a.VEPDir == b.VEPDir && a.DownloadsDir == b.DownloadsDir && a.RefDir == b.RefDir && a.YBrowseDir == b.YBrowseDir
}

func waitReferenceFlight(ctx context.Context, fl *referenceProbeFlight) (referenceProbeSnapshot, *auth.HTTPError) {
	select {
	case <-fl.done:
		return fl.snap, fl.herr
	case <-ctx.Done():
		return referenceProbeSnapshot{}, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Message: "Request cancelled.",
			Code:    "cancelled",
		}
	}
}

// --- Tools probe cache (POST /api/next/tools) ---

type nextToolsRequest struct {
	Diagnostics bool `json:"diagnostics"`
	Force       bool `json:"force"`
	CachedOnly  bool `json:"cachedOnly"`
}

type toolsWatchedPaths struct {
	PythonBin      string
	PythonBinDir   string
	RuntimeDir     string
	PixiEnvsDir    string
	ActivationFile string
}

type toolsCacheKey struct {
	WorkspaceGen   uint64
	Epoch          uint64
	Diagnostics    bool
	PythonBin      pathStatStamp
	PythonBinDir   pathStatStamp
	RuntimeDir     pathStatStamp
	PixiEnvsDir    pathStatStamp
	ActivationFile pathStatStamp
	PathDirsHash   [32]byte
}

type toolsProbeFlight struct {
	done  chan struct{}
	wsGen uint64
	epoch uint64
	key   toolsCacheKey
	raw   json.RawMessage
	ok    bool
	err   error
}

type toolsProbeSlot struct {
	hasSnap bool
	key     toolsCacheKey
	raw     json.RawMessage
	flight  *toolsProbeFlight
}

type toolsProbeCache struct {
	mu    sync.Mutex
	epoch uint64
	slots [2]toolsProbeSlot
}

type toolLicenseInfo struct {
	Name  string `json:"name"`
	Terms string `json:"terms"`
	URL   string `json:"url"`
}

type toolEligibilityEntry struct {
	Name                      string           `json:"name"`
	Group                     string           `json:"group"`
	CanInstall                bool             `json:"canInstall"`
	CanUninstall              bool             `json:"canUninstall"`
	LicenseAcceptanceRequired bool             `json:"licenseAcceptanceRequired"`
	License                   *toolLicenseInfo `json:"license,omitempty"`
}

type toolInventorySummary struct {
	Status string                 `json:"status"`
	Tools  []toolEligibilityEntry `json:"tools"`
}

func newToolsProbeCache() *toolsProbeCache {
	return &toolsProbeCache{}
}

func hashPathDirs(pathEnv string) [32]byte {
	h := sha256.New()
	seen := make(map[string]struct{}, 16)
	for _, entry := range filepath.SplitList(pathEnv) {
		dir := strings.TrimSpace(entry)
		if dir == "" {
			continue
		}
		if _, dup := seen[dir]; dup {
			continue
		}
		seen[dir] = struct{}{}
		writeStampToHash(h, statPathStamp(dir))
	}
	var sum [32]byte
	copy(sum[:], h.Sum(nil))
	return sum
}

func (s *Server) currentToolsWatchedPaths() toolsWatchedPaths {
	pyBin := strings.TrimSpace(s.cfg.PythonExecutable)
	if pyBin == "" && strings.TrimSpace(s.cfg.AppSupportDir) != "" {
		pyBin, _, _ = jobs.ResolveInstalledRuntimePython(s.cfg.AppSupportDir)
	}
	pyBinDir := ""
	if pyBin != "" {
		pyBinDir = filepath.Dir(pyBin)
	}
	runtimeDir := ""
	appDir := strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR"))
	if strings.TrimSpace(s.cfg.AppSupportDir) != "" {
		runtimeDir = filepath.Join(s.cfg.AppSupportDir, "runtime")
		if appDir == "" {
			appDir = filepath.Join(runtimeDir, "wgsextract-cli", "app")
		}
	}
	pixiEnvsDir := ""
	activationFile := ""
	if appDir != "" {
		pixiEnvsDir = filepath.Join(appDir, ".pixi", "envs")
		activationFile = filepath.Join(appDir, ".pixi", "wgsextract-activation.json")
	}
	return toolsWatchedPaths{
		PythonBin:      pyBin,
		PythonBinDir:   pyBinDir,
		RuntimeDir:     runtimeDir,
		PixiEnvsDir:    pixiEnvsDir,
		ActivationFile: activationFile,
	}
}

func computeToolsCacheKey(wsGen, epoch uint64, diagnostics bool, paths toolsWatchedPaths) toolsCacheKey {
	workerPath := ""
	for _, entry := range jobs.PythonBridgeEnv(nil, paths.PythonBin) {
		key, value, ok := strings.Cut(entry, "=")
		if ok && strings.EqualFold(key, "PATH") {
			workerPath = value
			break
		}
	}
	return toolsCacheKey{
		WorkspaceGen:   wsGen,
		Epoch:          epoch,
		Diagnostics:    diagnostics,
		PythonBin:      statPathStamp(paths.PythonBin),
		PythonBinDir:   statPathStamp(paths.PythonBinDir),
		RuntimeDir:     statPathStamp(paths.RuntimeDir),
		PixiEnvsDir:    statPathStamp(paths.PixiEnvsDir),
		ActivationFile: contentPathStamp(paths.ActivationFile),
		PathDirsHash:   hashPathDirs(workerPath),
	}
}

func toolsSlotIndex(diagnostics bool) int {
	if diagnostics {
		return 1
	}
	return 0
}

func (c *toolsProbeCache) invalidate() {
	c.mu.Lock()
	c.epoch++
	c.slots[0] = toolsProbeSlot{}
	c.slots[1] = toolsProbeSlot{}
	c.mu.Unlock()
}

func (c *toolsProbeCache) getOrProbe(
	ctx context.Context,
	owner *workspaceLease,
	diagnostics bool,
	force bool,
	keyFn func(epoch uint64) toolsCacheKey,
	probe func(workspaceSnapshot) (json.RawMessage, bool, error),
) (json.RawMessage, error) {
	producer, herr := owner.retainForWork()
	if herr != nil {
		return nil, herr
	}
	ws := producer.mustSnapshot()
	idx := toolsSlotIndex(diagnostics)

	c.mu.Lock()
	startEpoch := c.epoch
	curKey := keyFn(startEpoch)
	slot := &c.slots[idx]
	if !force && slot.hasSnap && slot.key == curKey {
		raw := slot.raw
		c.mu.Unlock()
		producer.Release()
		return raw, nil
	}
	if !force && slot.flight != nil && slot.flight.key == curKey {
		fl := slot.flight
		c.mu.Unlock()
		producer.Release()
		return waitToolsFlight(ctx, fl)
	}

	fl := &toolsProbeFlight{
		done:  make(chan struct{}),
		wsGen: ws.generation,
		epoch: startEpoch,
		key:   curKey,
	}
	slot.flight = fl
	c.mu.Unlock()

	go func() {
		defer producer.Release()
		raw, ok, err := probe(ws)
		fl.raw = raw
		fl.ok = ok
		fl.err = err

		c.mu.Lock()
		sl := &c.slots[idx]
		isLatest := sl.flight == fl
		if isLatest {
			sl.flight = nil
		}
		if isLatest && err == nil && ok && c.epoch == startEpoch && keyFn(startEpoch) == curKey {
			sl.hasSnap = true
			sl.key = curKey
			sl.raw = raw
		}
		c.mu.Unlock()
		close(fl.done)
	}()

	return waitToolsFlight(ctx, fl)
}

func waitToolsFlight(ctx context.Context, fl *toolsProbeFlight) (json.RawMessage, error) {
	select {
	case <-fl.done:
		return fl.raw, fl.err
	case <-ctx.Done():
		return nil, &auth.HTTPError{
			Status:  http.StatusServiceUnavailable,
			Message: "Request cancelled.",
			Code:    "cancelled",
		}
	}
}

func (s *Server) invalidateReferencesCache() {
	if s.refProbeCache != nil {
		s.refProbeCache.invalidate()
	}
}

// invalidateToolsCache drops the New UI tool inventory and Classic's cached `tools list` output.
func (s *Server) invalidateToolsCache() {
	if s.toolsProbeCache != nil {
		s.toolsProbeCache.invalidate()
	}
	s.invalidateClassicToolsListCache()
}
