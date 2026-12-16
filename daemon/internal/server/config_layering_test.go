package server

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func setupIsolatedLegacyPath(t *testing.T, home string) string {
	t.Helper()
	t.Setenv("HOME", home)
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, ".config", "wgsextract", "config.toml")
	case "windows":
		localAppData := filepath.Join(home, "AppData", "Local")
		t.Setenv("LOCALAPPDATA", localAppData)
		t.Setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", localAppData)
		return filepath.Join(localAppData, "theontho", "wgsextract", "config.toml")
	default:
		xdg := filepath.Join(home, ".config")
		t.Setenv("XDG_CONFIG_HOME", xdg)
		return filepath.Join(xdg, "wgsextract", "config.toml")
	}
}

func Test2753DesktopSettingsLayerLegacyUnderWorkspaceAndExplicitConfigIsolates(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}

	machineCfg := filepath.Join(t.TempDir(), "machine-config.toml")
	if err := os.WriteFile(machineCfg, []byte("use_type = \"commercial\"\nreference_library = \"/machine/ref\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	legacyBody := "temp_directory = \"/legacy/tmp\"\nreference_library = \"/legacy/ref\"\nuse_type = \"academic\"\n[storage]\nworking_copies = \"never\"\nworking_copy_max_size = 10.0\n"
	if err := os.WriteFile(legacyCfg, []byte(legacyBody), 0o600); err != nil {
		t.Fatal(err)
	}
	wsBody := "temp_directory = \"/workspace/tmp\"\noutput_directory = \"/workspace/outputs\"\n[storage]\nworking_copy_max_size = 50.0\n"
	if err := os.WriteFile(wsCfg, []byte(wsBody), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Default discovery mode (ExplicitConfigFile: false, WorkspaceDir set):
	//    machine defaults < legacy config < workspace config, and saves write only to workspace config.
	srv, err := New(Config{
		APIToken:              testDesktopToken,
		WorkspaceDir:          wsDir,
		MachineConfigFilePath: machineCfg,
		DetectNetworkCost:     func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, body := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200 (%v)", resp.StatusCode, body)
	}
	values, _ := body["values"].(map[string]any)
	if got := values["temp_directory"]; got != "/workspace/tmp" {
		t.Fatalf("temp_directory = %#v, want /workspace/tmp from workspace", got)
	}
	if got := values["output_directory"]; got != "/workspace/outputs" {
		t.Fatalf("output_directory = %#v, want /workspace/outputs from workspace", got)
	}
	if got := values["reference_library"]; got != "/legacy/ref" {
		t.Fatalf("reference_library = %#v, want /legacy/ref layered from legacy", got)
	}
	if got := values["use_type"]; got != "academic" {
		t.Fatalf("use_type = %#v, want academic layered from legacy over machine commercial", got)
	}
	if got := values["working_copies"]; got != "never" {
		t.Fatalf("working_copies = %#v, want never layered from legacy [storage]", got)
	}
	if got := values["working_copy_max_size"]; got != float64(50) && got != "50" && got != "50.0" {
		t.Fatalf("working_copy_max_size = %#v, want 50 from workspace [storage]", got)
	}

	// Saving through desktop Settings writes to workspace config and leaves legacy untouched.
	resp, saveBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   body["path"],
		"target": body["target"],
		"values": map[string]any{"keep_awake": true},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}
	savedValues, _ := saveBody["values"].(map[string]any)
	if got := savedValues["reference_library"]; got != "/legacy/ref" {
		t.Fatalf("after save, reference_library = %#v, want /legacy/ref still layered from legacy", got)
	}
	if got := savedValues["keep_awake"]; got != true {
		t.Fatalf("after save, keep_awake = %#v, want true", got)
	}
	gotLegacy, err := os.ReadFile(legacyCfg)
	if err != nil {
		t.Fatal(err)
	}
	if string(gotLegacy) != legacyBody {
		t.Fatalf("legacy config was mutated by desktop save:\ngot:  %q\nwant: %q", string(gotLegacy), legacyBody)
	}

	// In default discovery mode, preflight context leaves ConfigPath empty so Python layers config.
	if pctx := srv.buildPreflightContext(nil, true); pctx.ConfigPath != "" {
		t.Fatalf("default discovery PreflightContext.ConfigPath = %q, want empty", pctx.ConfigPath)
	}

	// 2. Explicit --config-file mode (ExplicitConfigFile: true):
	//    isolates strictly to that single file (no legacy, no machine defaults) and forwards ConfigPath.
	explicitCfg := filepath.Join(t.TempDir(), "explicit.toml")
	if err := os.WriteFile(explicitCfg, []byte("temp_directory = \"/explicit/tmp\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	explicitSrv, err := New(Config{
		APIToken:              testDesktopToken,
		ConfigFilePath:        explicitCfg,
		ExplicitConfigFile:    true,
		WorkspaceDir:          wsDir,
		MachineConfigFilePath: machineCfg,
		DetectNetworkCost:     func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer explicitSrv.Close()

	explicitTS := httptest.NewServer(explicitSrv.Handler())
	defer explicitTS.Close()
	resp, expBody := doJSON(t, explicitTS.Client(), http.MethodPost, explicitTS.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("explicit POST /api/next/settings = %d, want 200 (%v)", resp.StatusCode, expBody)
	}
	expValues, _ := expBody["values"].(map[string]any)
	if got := expValues["temp_directory"]; got != "/explicit/tmp" {
		t.Fatalf("explicit temp_directory = %#v, want /explicit/tmp", got)
	}
	if got := expValues["reference_library"]; got != "" && got != nil {
		t.Fatalf("explicit reference_library = %#v, want unset (no legacy/machine bleed)", got)
	}
	if got := expValues["output_directory"]; got != "" && got != nil {
		t.Fatalf("explicit output_directory = %#v, want unset (no workspace bleed)", got)
	}
	if got := expValues["use_type"]; got != "personal" && got != "" && got != nil {
		t.Fatalf("explicit use_type = %#v, want personal/unset (no machine commercial bleed)", got)
	}
	if pctx := explicitSrv.buildPreflightContext(nil, true); pctx.ConfigPath != explicitCfg {
		t.Fatalf("explicit PreflightContext.ConfigPath = %q, want %q", pctx.ConfigPath, explicitCfg)
	}

	// Verify jobs.Manager preserves nil Config for default discovery vs non-nil for explicit config.
	defaultMgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir:    t.TempDir(),
		ConfigPath: "",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer defaultMgr.Close(t.Context())
	if got := defaultMgr.ConfigPath(); got != "" {
		t.Fatalf("default Manager.ConfigPath() = %q, want empty", got)
	}

	explicitMgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir:    t.TempDir(),
		ConfigPath: explicitCfg,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer explicitMgr.Close(t.Context())
	if got := explicitMgr.ConfigPath(); got != explicitCfg {
		t.Fatalf("explicit Manager.ConfigPath() = %q, want %q", got, explicitCfg)
	}
}

func Test2753MergeConfigTOMLDocsRecursivelyMergesNestedTables(t *testing.T) {
	legacy := map[string]any{
		"y_trees": map[string]any{
			"mytree": map[string]any{
				"name":    "Legacy Tree",
				"version": "1.0",
				"tree":    "trees/mytree.json",
				"positions": map[string]any{
					"hg38": "trees/hg38.txt",
					"hg19": "trees/hg19.txt",
				},
			},
		},
	}
	workspace := map[string]any{
		"y_trees": map[string]any{
			"mytree": map[string]any{
				"name": "Workspace Tree",
				"positions": map[string]any{
					"hg38": "override/hg38.txt",
				},
			},
		},
	}

	merged := mergeConfigTOMLDocs(legacy, workspace)
	ytrees, _ := merged["y_trees"].(map[string]any)
	mytree, _ := ytrees["mytree"].(map[string]any)
	if mytree["name"] != "Workspace Tree" {
		t.Fatalf("name = %#v, want Workspace Tree", mytree["name"])
	}
	if mytree["version"] != "1.0" {
		t.Fatalf("version = %#v, want 1.0 inherited from legacy", mytree["version"])
	}
	if mytree["tree"] != "trees/mytree.json" {
		t.Fatalf("tree = %#v, want trees/mytree.json inherited from legacy", mytree["tree"])
	}
	positions, _ := mytree["positions"].(map[string]any)
	if positions["hg38"] != "override/hg38.txt" {
		t.Fatalf("positions.hg38 = %#v, want override/hg38.txt", positions["hg38"])
	}
	if positions["hg19"] != "trees/hg19.txt" {
		t.Fatalf("positions.hg19 = %#v, want trees/hg19.txt inherited from legacy", positions["hg19"])
	}
}
