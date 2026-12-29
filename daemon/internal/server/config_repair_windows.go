//go:build windows

package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const configReadOnlyRepairKey = "windowsConfigReadOnlyRepair3199"

// New runs before the desktop's 15-second readiness deadline.
const configRepairLockTimeout = time.Second

// Repair only the active workspace's declared config, before handlers can run Setup.
func (s *Server) repairStartupConfigReadOnly() {
	if s.cfg.CLIOnly || s.cfg.AppSettingsFilePath == "" || s.activeWorkspaceDir() == "" {
		return
	}
	snap, herr := s.snapshotBundleForRequest(s.serverCtx, nil)
	if herr != nil {
		return
	}
	path := filepath.Join(s.activeWorkspaceDir(), "config.toml")
	if !strings.EqualFold(filepath.Clean(s.activeConfigFilePath()), filepath.Clean(path)) {
		return
	}
	declared := false
	for _, page := range snap.manifest.Pages {
		for _, section := range page.Sections {
			for _, ctrl := range section.Controls {
				if ctrl.Kind != "configEditor" || ctrl.ConfigFile == nil {
					continue
				}
				candidate, err := declaredConfigPath(&ctrl, snap.bundleRoot, s.activeWorkspaceDir(), s.cfg.AppSupportDir)
				if err == nil && strings.EqualFold(candidate, path) {
					declared = true
				}
			}
		}
	}
	if !declared {
		return
	}
	changed, err := s.repairConfigReadOnly(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		log.Printf("wgsextractd: skipped config permissions repair for %q; startup continues; check permissions before saving: %v", path, err)
	} else if changed {
		log.Printf("wgsextractd: repaired read-only config %q once (Windows setup permissions, #3199)", path)
	}
}

func (s *Server) repairConfigReadOnly(path string) (bool, error) {
	path, err := filepath.Abs(path)
	if err != nil {
		return false, err
	}
	key := strings.ToLower(path)
	// A completed migration must not wait on either settings lock at startup.
	// Recheck under the locks below before recording any new repair.
	if doc, unreadable, err := readAppSettingsFile(s.cfg.AppSettingsFilePath); err == nil && !unreadable {
		markers, _ := doc[configReadOnlyRepairKey].(map[string]any)
		if done, _ := markers[key].(bool); done {
			return false, nil
		}
	}
	// Refuse redirected ancestors before the settings lock resolves its target.
	parent, err := confined.OpenDirNoFollow(filepath.Dir(path))
	if err != nil {
		return false, err
	}
	defer parent.Close()
	meta, err := confined.StatChildNoFollow(parent, filepath.Base(path))
	if err != nil {
		return false, err
	}
	if meta.IsSymlink || !meta.IsRegular || meta.Nlink != 1 || meta.IsOnlineOnly || meta.IsCloudPlaceholder {
		return false, confined.ErrNotRegular
	}
	changed := false
	err = auth.WithSettingsFileLockTimeout(path, configRepairLockTimeout, func(target string) error {
		if !strings.EqualFold(target, path) {
			return confined.ErrSymlink
		}
		return auth.WithSettingsFileLockTimeout(s.cfg.AppSettingsFilePath, configRepairLockTimeout, func(settingsPath string) error {
			doc, unreadable, err := readAppSettingsFile(settingsPath)
			if err != nil {
				return err
			}
			if unreadable {
				return errors.New("cannot record config repair in unreadable app settings")
			}
			markers, ok := doc[configReadOnlyRepairKey].(map[string]any)
			if doc[configReadOnlyRepairKey] != nil && !ok {
				return errors.New("cannot read previous config repair records")
			}
			if done, _ := markers[key].(bool); done {
				return nil
			}
			changed, err = confined.RepairReadOnlyFileInDir(parent, filepath.Base(path), func() error {
				if markers == nil {
					markers = make(map[string]any)
				}
				markers[key] = true
				doc[configReadOnlyRepairKey] = markers
				raw, err := json.MarshalIndent(doc, "", "  ")
				if err != nil {
					return err
				}
				return writeFileAtomic(settingsPath, append(raw, '\n'), 0o600)
			})
			return err
		})
	})
	return changed, err
}

func configSaveError(err error) error {
	if os.IsPermission(err) {
		return fmt.Errorf("Could not save config.toml. Check its permissions and clear Read-only in the file's Properties if needed: %w", err)
	}
	return err
}
