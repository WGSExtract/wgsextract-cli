package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// migrateLegacyDesktopState supports direct upgrades from v0.8.5–v0.8.7, which
// saved bundle state in the users workspace. Keep that root and its manifest:
// uninstall still needs its scripts to remove a runtime installed relative to it.
func migrateLegacyDesktopState(ctx context.Context, manifest *BundleManifest, usersRoot, workspaceRoot string) error {
	if usersRoot == workspaceRoot || !isManagedWorkspaceDir(usersRoot) {
		return nil
	}
	if _, err := os.Lstat(filepath.Join(workspaceRoot, "state.json")); err == nil {
		return nil
	} else if !os.IsNotExist(err) {
		return err
	}
	legacyManifest, err := LoadManifestFromRootWithOptions(ctx, usersRoot, nil)
	if err != nil || legacyManifest.ID != manifest.ID {
		return nil // A marker alone does not identify this bundle's saved state.
	}
	// Use the same confined read and size bound as the server's state reader.
	raw, err := confined.ReadRegularInRootNoFollow(ctx, usersRoot, "state.json", 8<<20, nil)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("read legacy workspace state: %w", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var state map[string]any
	if err := dec.Decode(&state); err != nil {
		return fmt.Errorf("decode legacy workspace state: %w", err)
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return fmt.Errorf("legacy workspace state must contain one JSON object")
	}
	if state == nil {
		return fmt.Errorf("legacy workspace state must contain a JSON object")
	}
	encoded, err := json.MarshalIndent(migrateLegacyWorkspaceTokens(state), "", "  ")
	if err != nil {
		return err
	}
	root, err := confined.CanonicalRoot(workspaceRoot)
	if err != nil {
		return err
	}
	dir, err := confined.OpenDirNoFollow(root)
	if err != nil {
		return err
	}
	defer dir.Close()
	// Publish only complete state; the legacy copy remains available for recovery.
	return confined.WriteFileAtomicInDir(dir, "state.json", append(encoded, '\n'), 0o600)
}

func migrateLegacyWorkspaceTokens(value any) any {
	switch value := value.(type) {
	case string:
		return strings.ReplaceAll(value, "{{bundleWorkspace}}", "{{usersWorkspace}}")
	case []any:
		for i, item := range value {
			value[i] = migrateLegacyWorkspaceTokens(item)
		}
	case map[string]any:
		for key, item := range value {
			value[key] = migrateLegacyWorkspaceTokens(item)
		}
	}
	return value
}
