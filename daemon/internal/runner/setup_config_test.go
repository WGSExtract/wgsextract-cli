package runner

import (
	"bytes"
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
	const partial = "# saved before setup\nthreads = 2\nlog_dir = ''\n[storage]\nworking_copies = 'never'\n"
	for _, tc := range []struct{ initial, want string }{
		{"", filepath.Join(users, "reference")},
		{partial, filepath.Join(users, "reference")},
		{"reference_library = 'my-custom-library'\n", "my-custom-library"},
		{"reflib = 'legacy'\n", "legacy"},
	} {
		if tc.initial != "" {
			if err := os.WriteFile(config, []byte(tc.initial), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		var got string
		summary, err := RunSetup(ctx, manifest, workspace, pm, func(event SetupEvent) {
			if event.Type == "step-start" {
				settings, err := readFlatTOMLStrings(config)
				if err != nil {
					t.Error(err)
				}
				var configured bool
				if got, configured = settings["reference_library"]; !configured {
					got = settings["reflib"]
				}
			}
		}, SetupRunOptions{UsersWorkspace: users, AppDataDir: appData})
		if err != nil || summary.Status != "ok" || got != tc.want {
			t.Fatalf("reference library at first step = %q, want %q (status %q, err %v)", got, tc.want, summary.Status, err)
		}
		if raw, err := os.ReadFile(config); err != nil || !bytes.Contains(raw, []byte(tc.initial)) {
			t.Fatalf("setup changed existing settings: %q (%v)", raw, err)
		}
	}
	invalid := []byte("threads = [\n")
	if err := os.WriteFile(config, invalid, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := RunSetup(ctx, manifest, workspace, pm, nil, SetupRunOptions{UsersWorkspace: users, AppDataDir: appData}); err == nil {
		t.Fatal("setup continued with malformed settings")
	}
	if raw, err := os.ReadFile(config); err != nil || !bytes.Equal(raw, invalid) {
		t.Fatalf("setup rewrote malformed config: %q (%v)", raw, err)
	}
}

func TestBootstrapConfigRespectsExistingChoices(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.toml")
	original := []byte("\uFEFFthreads = 2\nlog_dir = ''\n[storage]\nworking_copies = 'never'\n")
	if err := os.WriteFile(path, original, 0o600); err != nil {
		t.Fatal(err)
	}
	defaults := []byte("cpu_threads = 8\nlog_dir = 'logs'\nreference_library = 'reference'\n")
	for _, mode := range []string{"createIfMissing", "mergeMissing", "mergeMissing"} {
		if err := applyBootstrapConfig(path, mode, defaults); err != nil {
			t.Fatal(err)
		}
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if mode == "createIfMissing" && !bytes.Equal(raw, original) {
			t.Fatalf("changed existing settings: %s", raw)
		}
		settings, err := readFlatTOMLStrings(path)
		if err != nil || settings["threads"] != "2" || settings["log_dir"] != "" {
			t.Fatalf("lost existing settings: %s (%v)", raw, err)
		}
		if _, shadowed := settings["cpu_threads"]; shadowed {
			t.Fatal("bootstrap shadowed legacy threads setting")
		}
		if mode == "mergeMissing" && settings["reference_library"] != "reference" {
			t.Fatalf("missing root-level reference library: %s", raw)
		}
	}
}

func TestBootstrapTOMLHandlesUnicodePaths(t *testing.T) {
	got, err := bootstrapTOML("\uFEFF" + `{"contents":"reference_library = 'Zoë/資料'"}`)
	if err != nil || string(got) != "reference_library = 'Zoë/資料'" {
		t.Fatalf("bootstrap path changed: %q (%v)", got, err)
	}
}
