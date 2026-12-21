package server

import (
	"maps"
	"time"
)

// lastToolsCheck is a historical result, not the stat-keyed probe cache. Reading
// it never starts installed programs or makes network requests.
func (s *Server) lastToolsCheck() map[string]any {
	record, _ := s.readAppSettingsMap()["lastToolsCheck"].(map[string]any)
	if record["workspace"] != s.activeWorkspaceDir() {
		return nil
	}
	inventory, _ := record["inventory"].(map[string]any)
	status, _ := inventory["status"].(string)
	switch status {
	case "ok":
		if tools, ok := inventory["tools"].([]any); !ok || tools == nil {
			return nil
		}
	case "runtime_unavailable", "check_rejected", "check_failed", "check_timed_out":
	default:
		return nil
	}
	checkedAt, _ := inventory["checkedAt"].(string)
	if _, err := time.Parse(time.RFC3339, checkedAt); err != nil {
		return nil
	}
	// Keep the health history across updates, but not a version from an older bundle.
	version, hasVersion := record["version"].(string)
	if !hasVersion || version != s.toolsCheckVersion() {
		inventory = maps.Clone(inventory)
		delete(inventory, "cliVersion")
	}
	return inventory
}

func (s *Server) toolsCheckVersion() string {
	s.bundleMu.RLock()
	defer s.bundleMu.RUnlock()
	if s.manifest != nil && s.manifest.Version != "" {
		return s.manifest.Version
	}
	return s.cfg.AppVersion
}

func (s *Server) rememberToolsCheck(workspace string, inventory map[string]any) error {
	version := s.toolsCheckVersion()
	summary := map[string]any{"status": inventory["status"], "checkedAt": inventory["checkedAt"]}
	if inventory["status"] == "ok" {
		if version, ok := inventory["cliVersion"].(string); ok && version != "" {
			summary["cliVersion"] = version
		}
		tools := []any{}
		rows, _ := inventory["tools"].([]any)
		for _, item := range rows {
			tool, ok := item.(map[string]any)
			if !ok {
				continue
			}
			// Keep health only; diagnostic paths and provenance belong to the live inventory.
			tools = append(tools, map[string]any{"name": tool["name"], "group": tool["group"], "status": tool["status"]})
		}
		summary["tools"] = tools
	}
	return s.updateAppSettingsMapWithRecovery(func(settings map[string]any) {
		record, _ := settings["lastToolsCheck"].(map[string]any)
		previous, _ := record["inventory"].(map[string]any)
		previousAt, _ := previous["checkedAt"].(string)
		checkedAt, _ := summary["checkedAt"].(string)
		previousTime, previousErr := time.Parse(time.RFC3339, previousAt)
		checkedTime, checkedErr := time.Parse(time.RFC3339, checkedAt)
		if record["workspace"] == workspace && previousErr == nil && checkedErr == nil && previousTime.After(checkedTime) {
			return
		}
		settings["lastToolsCheck"] = map[string]any{"workspace": workspace, "version": version, "inventory": summary}
	}, false)
}
