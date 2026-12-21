package server

// lastToolsCheck is a historical result, not the stat-keyed probe cache. Reading
// it never starts installed programs or makes network requests.
func (s *Server) lastToolsCheck() map[string]any {
	record, _ := s.readAppSettingsMap()["lastToolsCheck"].(map[string]any)
	if record["workspace"] != s.activeWorkspaceDir() {
		return nil
	}
	inventory, _ := record["inventory"].(map[string]any)
	return inventory
}

func (s *Server) rememberToolsCheck(workspace string, inventory map[string]any) error {
	summary := map[string]any{"status": inventory["status"], "checkedAt": inventory["checkedAt"]}
	if inventory["status"] == "ok" {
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
	return s.updateAppSettingsMap(func(settings map[string]any) {
		settings["lastToolsCheck"] = map[string]any{"workspace": workspace, "inventory": summary}
	})
}
