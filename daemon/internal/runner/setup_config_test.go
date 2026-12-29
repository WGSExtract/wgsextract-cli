package runner

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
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

// A library still holding genomes in <reference_library>/genomes keeps them
// there however the existing config spells the setting. The reference genomes
// never share a folder with the user's own genomes.
func TestDesktopSetupKeepsNestedReferenceGenomes(t *testing.T) {
	ctx := context.Background()
	source := filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract")
	pm := NewProcessManager(ProcessManagerOptions{})
	// @name is a path for a literal string, #name the same path as a basic string.
	for _, tc := range []struct{ name, config, want string }{
		{"basic", "reference_library = #lib\n", "@nested"},
		{"literal", "reference_library = '@lib'\n", "@nested"},
		{"compact", "reference_library=#lib\n", "@nested"},
		{"alias", "reflib = '@lib'\n", "@nested"},
		{"explicit", "reference_library = '@lib'\nreference_genome_library = '@other'\n", "@other"},
		{"explicit blank", "reference_library = '@lib'\nreference_genome_library = ''\n", ""},
		{"nested user genomes literal", "reference_library = '@lib'\nmygenomes_library = '@nested'\n", "@usergenomes"},
		{"nested user genomes basic", "reference_library = #lib\nmygenomes_library = #nested\n", "@refgenomes"},
		{"home-relative reference", "reference_library = '~/custom reference 東京'\n", "@nested"},
		{"home-relative user genomes", "reference_library = '@lib'\nmygenomes_library = '~/custom reference 東京/genomes'\n", "@usergenomes"},
		{"old user genomes literal", "mygenomes_library = '@usergenomes'\n", "@refgenomes"},
		{"old user genomes alias", "genomes = #usergenomes\n", "@refgenomes"},
		{"old user genomes link", "mygenomes_library = '@link'\n", "@refgenomes"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("HOME", root)
			t.Setenv("USERPROFILE", root)
			appData := filepath.Join(root, "app data")
			workspace, users, err := PrepareDesktopWorkspace(ctx, source, appData, filepath.Join(root, "user files"))
			if err != nil {
				t.Fatal(err)
			}
			manifest, err := LoadManifestFromRoot(workspace)
			if err != nil {
				t.Fatal(err)
			}
			manifest.Setup = &SetupSection{Steps: []SetupStep{{ID: "probe", Kind: "pathTool", Value: testPathToolValue(t)}}}
			library := filepath.Join(root, "custom reference 東京")
			userGenomes := filepath.Join(users, "genomes")
			link := filepath.Join(root, "my genomes")
			if strings.Contains(tc.config, "@link") {
				if runtime.GOOS == "windows" {
					t.Skip("symlinks need privileges on Windows")
				}
				if err := os.Symlink(userGenomes, link); err != nil {
					t.Fatal(err)
				}
			}
			var genomes []string
			for _, folder := range []string{filepath.Join(library, "genomes"), userGenomes} {
				if err := os.MkdirAll(folder, 0o755); err != nil {
					t.Fatal(err)
				}
				genome := filepath.Join(folder, "hs38.fa.gz")
				if err := os.WriteFile(genome, []byte("x"), 0o600); err != nil {
					t.Fatal(err)
				}
				genomes = append(genomes, genome)
			}
			paths := strings.NewReplacer(
				"#lib", strconv.Quote(library), "#nested", strconv.Quote(filepath.Join(library, "genomes")),
				"#usergenomes", strconv.Quote(userGenomes),
				"@lib", library, "@nested", filepath.Join(library, "genomes"), "@other", filepath.Join(root, "other"),
				"@usergenomes", userGenomes, "@refgenomes", filepath.Join(users, "reference-genomes"), "@link", link,
			)
			initial := paths.Replace(tc.config)
			config := filepath.Join(users, "config.toml")
			if err := os.WriteFile(config, []byte(initial), 0o600); err != nil {
				t.Fatal(err)
			}
			summary, err := RunSetup(ctx, manifest, workspace, pm, nil, SetupRunOptions{UsersWorkspace: users, AppDataDir: appData})
			if err != nil || summary.Status != "ok" {
				t.Fatalf("setup status %q: %v", summary.Status, err)
			}
			settings, err := readFlatTOMLStrings(config)
			if err != nil {
				t.Fatal(err)
			}
			if got, want := settings["reference_genome_library"], paths.Replace(tc.want); got != want {
				t.Fatalf("reference_genome_library = %q from %q, want %q", got, initial, want)
			}
			if raw, err := os.ReadFile(config); err != nil || !bytes.Contains(raw, []byte(initial)) {
				t.Fatalf("setup changed existing settings: %q (%v)", raw, err)
			}
			for _, genome := range genomes {
				if _, err := os.Stat(genome); err != nil {
					t.Fatal(err)
				}
			}
		})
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
		if err := applyBootstrapConfig(path, mode, defaults, filepath.Dir(path), filepath.Dir(path)); err != nil {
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

func TestReferenceGenomeLibraryRelativeRoot(t *testing.T) {
	workspace := t.TempDir()
	nested := filepath.Join(workspace, "legacy", "genomes")
	if err := os.MkdirAll(nested, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(nested, "ref.fa"), []byte("reference"), 0o600); err != nil {
		t.Fatal(err)
	}
	got, ok := referenceGenomeLibrary(map[string]any{"reference_library": "legacy"}, filepath.Join(workspace, "default"), workspace, workspace)
	if !ok || got != nested {
		t.Fatalf("got %q, %v; want %q", got, ok, nested)
	}
}
