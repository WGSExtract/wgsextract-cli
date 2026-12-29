package server

import (
	"crypto/sha256"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const maxSettingsCacheEntries = 64

type settingsFileStamp struct {
	id      confined.ObjectID
	size    int64
	mtimeNs int64
	ctimeNs int64
}

func stampFromMeta(m confined.FileMeta) settingsFileStamp {
	return settingsFileStamp{
		id:      m.ObjectID(),
		size:    m.Size,
		mtimeNs: m.MtimeNs,
		ctimeNs: m.CtimeNs,
	}
}

type cachedViewerSettings struct {
	digest [sha256.Size]byte
	stamp  settingsFileStamp
	value  viewerSettingsTOML
}

type cachedBundleState struct {
	digest          [sha256.Size]byte
	stamp           settingsFileStamp
	savedConfigPath string
}

type cachedConfigDoc struct {
	stamp  settingsFileStamp
	digest [sha256.Size]byte
	doc    map[string]any
}

// settingsFileCache provides a bounded, thread-safe in-memory cache for parsed
// settings files read on hot HTTP paths. Entries require matching metadata;
// all parsed values also require a matching content digest. Zero value is ready for use.
type settingsFileCache struct {
	mu          sync.RWMutex
	viewerTOML  map[string]cachedViewerSettings
	bundleState map[string]cachedBundleState
	configDocs  map[string]cachedConfigDoc
}

func cloneViewerSettingsTOML(in viewerSettingsTOML) viewerSettingsTOML {
	out := in
	if in.ServerAllowedPaths != nil {
		out.ServerAllowedPaths = append([]string(nil), in.ServerAllowedPaths...)
	}
	return out
}

func deepCloneSettingsValue(v any) any {
	switch typed := v.(type) {
	case map[string]any:
		return deepCloneSettingsMap(typed)
	case []any:
		cp := make([]any, len(typed))
		for i, elem := range typed {
			cp[i] = deepCloneSettingsValue(elem)
		}
		return cp
	case []string:
		return append([]string(nil), typed...)
	default:
		return v
	}
}

func deepCloneSettingsMap(in map[string]any) map[string]any {
	if in == nil {
		return map[string]any{}
	}
	out := make(map[string]any, len(in))
	for k, v := range in {
		out[k] = deepCloneSettingsValue(v)
	}
	return out
}

func (c *settingsFileCache) getViewerTOML(canonicalPath string, stamp settingsFileStamp, digest [sha256.Size]byte) (viewerSettingsTOML, bool) {
	c.mu.RLock()
	entry, ok := c.viewerTOML[canonicalPath]
	c.mu.RUnlock()
	if !ok || !stamp.id.Valid() || entry.stamp != stamp || entry.digest != digest {
		return viewerSettingsTOML{}, false
	}
	return cloneViewerSettingsTOML(entry.value), true
}

func (c *settingsFileCache) putViewerTOML(canonicalPath string, stamp settingsFileStamp, digest [sha256.Size]byte, value viewerSettingsTOML) {
	cloned := cloneViewerSettingsTOML(value)
	c.mu.Lock()
	if c.viewerTOML == nil {
		c.viewerTOML = make(map[string]cachedViewerSettings)
	}
	if _, exists := c.viewerTOML[canonicalPath]; !exists && len(c.viewerTOML) >= maxSettingsCacheEntries {
		for k := range c.viewerTOML {
			delete(c.viewerTOML, k)
			break
		}
	}
	c.viewerTOML[canonicalPath] = cachedViewerSettings{stamp: stamp, digest: digest, value: cloned}
	c.mu.Unlock()
}

func (c *settingsFileCache) getBundleState(key string, stamp settingsFileStamp, digest [sha256.Size]byte) (string, bool) {
	c.mu.RLock()
	entry, ok := c.bundleState[key]
	c.mu.RUnlock()
	if !ok || !stamp.id.Valid() || entry.stamp != stamp || entry.digest != digest {
		return "", false
	}
	return entry.savedConfigPath, true
}

func (c *settingsFileCache) putBundleState(key string, stamp settingsFileStamp, digest [sha256.Size]byte, savedConfigPath string) {
	c.mu.Lock()
	if c.bundleState == nil {
		c.bundleState = make(map[string]cachedBundleState)
	}
	if _, exists := c.bundleState[key]; !exists && len(c.bundleState) >= maxSettingsCacheEntries {
		for k := range c.bundleState {
			delete(c.bundleState, k)
			break
		}
	}
	c.bundleState[key] = cachedBundleState{stamp: stamp, digest: digest, savedConfigPath: savedConfigPath}
	c.mu.Unlock()
}

func (c *settingsFileCache) getConfigDoc(canonicalPath string, stamp settingsFileStamp, digest [sha256.Size]byte) (map[string]any, bool) {
	c.mu.RLock()
	entry, ok := c.configDocs[canonicalPath]
	c.mu.RUnlock()
	if !ok || !stamp.id.Valid() || entry.stamp != stamp || entry.digest != digest {
		return nil, false
	}
	return deepCloneSettingsMap(entry.doc), true
}

func (c *settingsFileCache) putConfigDoc(canonicalPath string, stamp settingsFileStamp, digest [sha256.Size]byte, doc map[string]any) {
	cloned := deepCloneSettingsMap(doc)
	c.mu.Lock()
	if c.configDocs == nil {
		c.configDocs = make(map[string]cachedConfigDoc)
	}
	if _, exists := c.configDocs[canonicalPath]; !exists && len(c.configDocs) >= maxSettingsCacheEntries {
		for k := range c.configDocs {
			delete(c.configDocs, k)
			break
		}
	}
	c.configDocs[canonicalPath] = cachedConfigDoc{stamp: stamp, digest: digest, doc: cloned}
	c.mu.Unlock()
}
