package server

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const maxConfigFingerprintBytes = 1 << 20

type configLayerSnapshot struct {
	Path       string
	Identity   FileIdentity
	Content    []byte
	OnlineOnly bool
}

// configLayerFingerprint uses contents when available, independent of device,
// inode and timestamps. Online-only layers use size/mtime without recalling data.
func configLayerFingerprint(layers []configLayerSnapshot) string {
	if len(layers) == 0 {
		return ""
	}
	type layerContentIdentity struct {
		Path    string
		State   string
		SHA256  string
		Size    int64
		MtimeNs int64
	}
	identities := make([]layerContentIdentity, 0, len(layers))
	for _, layer := range layers {
		if len(layer.Content) > maxConfigFingerprintBytes {
			return ""
		}
		identity := layerContentIdentity{Path: filepath.Clean(layer.Path), State: "absent"}
		if layer.OnlineOnly {
			identity.State = "online-only"
			identity.Size = layer.Identity.Size
			identity.MtimeNs = layer.Identity.MtimeNs
		} else if layer.Identity.IsRegular {
			identity.State = "content"
			sum := sha256.Sum256(layer.Content)
			identity.SHA256 = hex.EncodeToString(sum[:])
		}
		identities = append(identities, identity)
	}
	raw, err := json.Marshal(identities)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return "config-layers-v1:" + hex.EncodeToString(sum[:])
}

// Metadata excludes residency and object IDs so hydration and eviction do not
// invalidate unchanged layers when either receipt could not read every layer.
func configLayerFingerprints(layers []configLayerSnapshot) jobs.ConfigFingerprints {
	content := configLayerFingerprint(layers)
	if content == "" {
		return jobs.ConfigFingerprints{}
	}
	type layerMetadata struct {
		Path    string
		Present bool
		Size    int64
		MtimeNs int64
	}
	metadata := make([]layerMetadata, 0, len(layers))
	allLocal := true
	for _, layer := range layers {
		entry := layerMetadata{Path: filepath.Clean(layer.Path), Present: layer.Identity.IsRegular || layer.OnlineOnly}
		if entry.Present {
			entry.Size = layer.Identity.Size
			entry.MtimeNs = layer.Identity.MtimeNs
		}
		metadata = append(metadata, entry)
		allLocal = allLocal && !layer.OnlineOnly
	}
	raw, err := json.Marshal(metadata)
	if err != nil {
		return jobs.ConfigFingerprints{}
	}
	sum := sha256.Sum256(raw)
	return jobs.ConfigFingerprints{Content: content, Metadata: "config-layers-v1:" + hex.EncodeToString(sum[:]), AllLocal: allLocal}
}

func configLayerPath(path, canonical string, resolveErr error) string {
	if resolveErr == nil {
		return filepath.Clean(canonical)
	}
	return filepath.Clean(path)
}

func configReadMetadataEqual(before, after os.FileInfo) bool {
	return before.Size() == after.Size() && before.ModTime().Equal(after.ModTime())
}

// readConfigLayer bounds reads even if a file grows after the initial stat.
// Both consistency stats come from the same open handle; no object ID is needed.
func (s *Server) readConfigLayer(path string) (configLayerSnapshot, error) {
	canonical, resolveErr := auth.RealPathAllowingMissing(path)
	resolved := configLayerPath(path, canonical, resolveErr)
	layer := configLayerSnapshot{Path: resolved}
	info, err := os.Stat(resolved)
	if errors.Is(err, os.ErrNotExist) {
		return layer, nil
	}
	if err != nil {
		return layer, err
	}
	return s.readConfigLayerInfo(layer, info)
}

func (s *Server) readConfigLayerInfo(layer configLayerSnapshot, info os.FileInfo) (configLayerSnapshot, error) {
	if info.IsDir() {
		return layer, errors.New("configuration layer is a directory")
	}
	onlineOnly, err := s.checkPlatformOnlineOnly(context.Background(), layer.Path)
	if err != nil {
		return layer, err
	}
	if onlineOnly {
		layer.Identity = statIdentity(info)
		layer.OnlineOnly = true
		return layer, nil
	}
	if !info.Mode().IsRegular() && info.Mode()&os.ModeIrregular == 0 {
		return layer, errors.New("configuration layer is not a regular file")
	}
	if info.Size() > maxConfigFingerprintBytes {
		return layer, errors.New("configuration layer is too large")
	}
	f, err := openConfigFile(layer.Path)
	if err != nil {
		return layer, err
	}
	defer f.Close()
	before, err := f.Stat()
	if err != nil {
		return layer, err
	}
	layer.Identity, err = fileHandleIdentity(f)
	if err != nil {
		return layer, err
	}
	if !layer.Identity.IsRegular || before.Size() > maxConfigFingerprintBytes {
		return layer, errors.New("configuration layer is not a small regular file")
	}
	layer.Content, err = io.ReadAll(io.LimitReader(f, maxConfigFingerprintBytes+1))
	if err != nil {
		return layer, err
	}
	after, err := f.Stat()
	if err != nil {
		return layer, err
	}
	if len(layer.Content) > maxConfigFingerprintBytes || !configReadMetadataEqual(before, after) {
		return layer, errors.New("configuration layer changed during read")
	}
	return layer, nil
}

// configFingerprint records ordered paths, presence and content hashes, without
// storing configuration values in job history. An unreadable/oversize layer cannot match.
func (s *Server) configFingerprint() jobs.ConfigFingerprints {
	var layers []configLayerSnapshot
	err := dataless.WithoutRecall(func() error {
		for _, path := range s.effectiveConfigLayerPaths() {
			layer, err := s.readConfigLayer(path)
			if err != nil {
				return err
			}
			layers = append(layers, layer)
		}
		return nil
	})
	if err != nil {
		return jobs.ConfigFingerprints{}
	}
	return configLayerFingerprints(layers)
}

func (s *Server) bindConfigFingerprint(mgr *jobs.Manager) {
	if mgr == nil {
		return
	}
	// Each capture uses a detached snapshot of the workspace paths. Rebinding
	// a relocated manager invalidates captures still using the previous resolver.
	s.bundleMu.RLock()
	resolver := &Server{cfg: s.cfg, configFilePath: s.configFilePath, workspaceDir: s.workspaceDir}
	s.bundleMu.RUnlock()
	mgr.SetConfigFingerprint(resolver.configFingerprint)
}
