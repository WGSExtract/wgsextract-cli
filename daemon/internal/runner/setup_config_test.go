package runner

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// A packaged install used to put the reference templates inside the runtime,
// where actions couldn't find them and the uninstaller refused to remove them.
func TestDesktopSetupConfigBeforeFirstStep(t *testing.T) {
	ctx := context.Background()
	source := filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract")
	root := t.TempDir()
	appData := filepath.Join(root, "app data")
	workspace, users, err := PrepareDesktopWorkspace(ctx, source, appData, filepath.Join(root, "user files"))
	if err != nil {
		t.Fatal(err)
	}
	manifest, err := LoadManifestFromRoot(workspace)
	if err != nil {
		t.Fatal(err)
	}
	// Exercise the shipped bootstrap script without installing any tools.
	manifest.Setup = &SetupSection{Steps: []SetupStep{{ID: "probe", Kind: "pathTool", Value: testPathToolValue(t)}}}
	config := filepath.Join(users, "config.toml")
	pm := NewProcessManager(ProcessManagerOptions{})
	for _, want := range []string{filepath.Join(users, "reference"), "my-custom-library"} {
		var got string
		summary, err := RunSetup(ctx, manifest, workspace, pm, func(event SetupEvent) {
			if event.Type == "step-start" {
				settings, err := readFlatTOMLStrings(config)
				if err != nil {
					t.Error(err)
				}
				got = settings["reference_library"]
			}
		}, SetupRunOptions{UsersWorkspace: users, AppDataDir: appData})
		if err != nil || summary.Status != "ok" || got != want {
			t.Fatalf("reference library at first step = %q, want %q (status %q, err %v)", got, want, summary.Status, err)
		}
		if err := os.WriteFile(config, []byte("reference_library = 'my-custom-library'\n"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
}
