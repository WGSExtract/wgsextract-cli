package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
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
	decodeErr := dec.Decode(&state)
	var extra any
	malformed := decodeErr != nil || state == nil || dec.Decode(&extra) != io.EOF
	if malformed {
		// An empty object lets the server supply its normal defaults. Persist it
		// so a launch before the next UI save does not reimport corrupt bytes.
		// Keep the legacy original untouched for recovery, including truncation.
		state = map[string]any{}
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
	if err := confined.WriteFileAtomicInDir(dir, "state.json", append(encoded, '\n'), 0o600); err != nil {
		return err
	}
	if malformed {
		log.Printf("Saved app state could not be read; it was reset and the old file was kept at %s.", filepath.Join(usersRoot, "state.json"))
	}
	return nil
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
