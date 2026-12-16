package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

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

func Test2753LegacyOnlyDesktopSettingsSavesToLegacyFile(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("temp_directory = \"/legacy/tmp\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	if got := srv.ActiveConfigFilePath(); got != legacyCfg {
		t.Fatalf("legacy-only ActiveConfigFilePath() = %q, want %q", got, legacyCfg)
	}

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200 (%v)", resp.StatusCode, body)
	}
	if body["path"] != legacyCfg {
		t.Fatalf("settings path = %v, want legacy %q", body["path"], legacyCfg)
	}

	resp, saveBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   body["path"],
		"target": body["target"],
		"values": map[string]any{"keep_awake": true},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}
	rawLegacy, err := os.ReadFile(legacyCfg)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(rawLegacy), "keep_awake = true") {
		t.Fatalf("legacy config missing saved keep_awake = true: %q", string(rawLegacy))
	}
	if _, err := os.Stat(filepath.Join(wsDir, "config.toml")); !os.IsNotExist(err) {
		t.Fatalf("workspace config should not be created for legacy-only install")
	}
}

func Test2753StartupConfigMergesAliasesAndFailsClosedOnMalformedLayer(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	machineCfg := filepath.Join(t.TempDir(), "machine.toml")
	if err := os.WriteFile(machineCfg, []byte("reflib = \"/machine/ref\"\ngenomes = \"/machine/genomes\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("outdir = \"/legacy/out\"\nreflib = \"/legacy/ref\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("output_directory = \"/ws/out\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	doc, primary, err := LoadEffectiveStartupConfig(StartupConfigOptions{
		WorkspaceDir:          wsDir,
		MachineConfigFilePath: machineCfg,
	})
	if err != nil {
		t.Fatalf("LoadEffectiveStartupConfig failed: %v", err)
	}
	if primary != wsCfg {
		t.Fatalf("primary = %q, want %q", primary, wsCfg)
	}
	if doc["output_directory"] != "/ws/out" {
		t.Fatalf("output_directory = %v, want /ws/out (overriding legacy outdir alias)", doc["output_directory"])
	}
	if doc["reference_library"] != "/legacy/ref" {
		t.Fatalf("reference_library = %v, want /legacy/ref (overriding machine reflib alias)", doc["reference_library"])
	}
	if doc["mygenomes_library"] != "/machine/genomes" {
		t.Fatalf("mygenomes_library = %v, want /machine/genomes (normalized from genomes alias)", doc["mygenomes_library"])
	}

	// Malformed workspace config must fail closed rather than silently falling back to legacy.
	if err := os.WriteFile(wsCfg, []byte("cpu_threads = [\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := LoadEffectiveStartupConfig(StartupConfigOptions{
		WorkspaceDir:          wsDir,
		MachineConfigFilePath: machineCfg,
	}); err == nil {
		t.Fatal("expected error for malformed workspace config.toml, got nil")
	}
}

func Test2753EffectiveConfiguredDataRootsDoNotUnionShadowedLowerLayer(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	legacyRef := filepath.Join(home, "legacy-ref")
	wsRef := filepath.Join(home, "ws-ref")
	legacyGenomes := filepath.Join(home, "legacy-genomes")
	for _, dir := range []string{wsDir, legacyRef, wsRef, legacyGenomes} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("reflib = "+mustJSON(t, legacyRef)+"\ngenomes = "+mustJSON(t, legacyGenomes)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("reference_library = "+mustJSON(t, wsRef)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	roots := srv.mergeConfiguredDataRoots(nil)
	if !slices.Contains(roots, filepath.Clean(wsRef)) {
		t.Fatalf("expected effective wsRef %q in %v", wsRef, roots)
	}
	if !slices.Contains(roots, filepath.Clean(legacyGenomes)) {
		t.Fatalf("expected inherited legacyGenomes %q in %v", legacyGenomes, roots)
	}
	if slices.Contains(roots, filepath.Clean(legacyRef)) {
		t.Fatalf("shadowed lower-layer legacyRef %q must NOT be unioned into %v", legacyRef, roots)
	}
}

func Test2753AllowedRootsUseEffectiveListAndWriteOnlyOverride(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	dirA := filepath.Join(home, "data-a")
	dirB := filepath.Join(home, "data-b")
	for _, dir := range []string{wsDir, dirA, dirB} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	canonA, err := filepath.EvalSymlinks(dirA)
	if err != nil {
		t.Fatal(err)
	}
	canonB, err := filepath.EvalSymlinks(dirB)
	if err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	legacyBody := "server_allowed_paths = [" + mustJSON(t, canonA) + "]\n"
	if err := os.WriteFile(legacyCfg, []byte(legacyBody), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, settingsBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	resp, addBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/allowed-roots", map[string]any{
		"path":                   settingsBody["path"],
		"target":                 settingsBody["target"],
		"action":                 "add",
		"expected":               []string{canonA},
		"folder":                 canonB,
		"confirmedCanonicalPath": canonB,
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/allowed-roots = %d, want 200 (%v)", resp.StatusCode, addBody)
	}
	gotLegacy, err := os.ReadFile(legacyCfg)
	if err != nil {
		t.Fatal(err)
	}
	if string(gotLegacy) != legacyBody {
		t.Fatalf("legacy config was mutated by allowed-roots save")
	}
	wsDoc, err := readConfigTOMLDoc(wsCfg)
	if err != nil {
		t.Fatal(err)
	}
	gotRoots := extractAllowedRoots(wsDoc)
	if !slices.Equal(gotRoots, []string{canonA, canonB}) {
		t.Fatalf("workspace server_allowed_paths = %v, want [%s %s]", gotRoots, canonA, canonB)
	}
}

func Test2753ReferenceProbeCacheInvalidatesOnLegacyConfigEdit(t *testing.T) {
	home := t.TempDir()
	wsCfg := filepath.Join(home, "wgs-extract", "config.toml")
	legacyCfg := filepath.Join(home, ".config", "wgsextract", "config.toml")
	for _, p := range []string{wsCfg, legacyCfg} {
		if err := os.MkdirAll(filepath.Dir(p), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(legacyCfg, []byte("reference_library = \"/ref/v1\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(wsCfg, []byte("cpu_threads = 4\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	cache := newReferenceProbeCache()
	ws := workspaceSnapshot{generation: 1}
	layers := []string{legacyCfg, wsCfg}
	probes := 0
	probeFn := func(context.Context) (referenceProbeSnapshot, *auth.HTTPError) {
		probes++
		return referenceProbeSnapshot{
			StatusJSON: json.RawMessage(`{"ok":true}`),
			Paths:      extractReferenceWatchedPathsWithLayers(layers, json.RawMessage(`{}`)),
		}, nil
	}

	if _, herr := cache.getOrProbeLayers(context.Background(), ws, layers, false, probeFn); herr != nil {
		t.Fatalf("first probe failed: %v", herr)
	}
	if _, herr := cache.getOrProbeLayers(context.Background(), ws, layers, false, probeFn); herr != nil {
		t.Fatalf("cached probe failed: %v", herr)
	}
	if probes != 1 {
		t.Fatalf("expected 1 probe before legacy edit, got %d", probes)
	}

	// Edit inherited legacy config (different size + future mtime).
	if err := os.WriteFile(legacyCfg, []byte("reference_library = \"/ref/version-two\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(legacyCfg, future, future)

	if _, herr := cache.getOrProbeLayers(context.Background(), ws, layers, false, probeFn); herr != nil {
		t.Fatalf("post-edit probe failed: %v", herr)
	}
	if probes != 2 {
		t.Fatalf("expected cache invalidation after legacy config edit (probes=2), got %d", probes)
	}
}

func Test2753DaemonToWorkerDistinctWorkspacesAndExplicitConfig(t *testing.T) {
	pyBin := strings.TrimSpace(os.Getenv("WGSE_PYTHON"))
	if pyBin == "" {
		var err error
		pyBin, err = exec.LookPath("python3")
		if err != nil {
			t.Skip("python interpreter unavailable")
		}
	}

	home := t.TempDir()
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	wsA := filepath.Join(home, "workspace-a")
	wsB := filepath.Join(home, "workspace-b")
	legacyRef := filepath.Join(home, "legacy-ref")
	refA := filepath.Join(home, "ref-a")
	refExplicit := filepath.Join(home, "ref-explicit")
	for _, dir := range []string{wsA, wsB, legacyRef, refA, refExplicit} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(legacyCfg, []byte("reference_library = "+mustJSON(t, legacyRef)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Workspace A overrides reference_library; Workspace B leaves it unset (inheriting legacy).
	if err := os.WriteFile(filepath.Join(wsA, "config.toml"), []byte("reference_library = "+mustJSON(t, refA)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(wsB, "config.toml"), []byte("cpu_threads = 4\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	explicitCfg := filepath.Join(home, "explicit.toml")
	if err := os.WriteFile(explicitCfg, []byte("reference_library = "+mustJSON(t, refExplicit)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	runStatus := func(wsDir, cfgPath string) string {
		t.Helper()
		spawner := &jobs.ExecWorkerSpawner{
			Executable: pyBin,
			Args:       []string{"-m", "wgsextract_cli.server.worker"},
		}
		mgr, err := jobs.NewManager(jobs.ManagerOptions{
			JobsDir:      t.TempDir(),
			WorkspaceDir: wsDir,
			ConfigPath:   cfgPath,
			Allowed:      []string{home},
			Spawner:      spawner,
		})
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		defer mgr.Close(context.Background())

		snap, err := mgr.Submit(jobs.SubmitRequest{
			Op:     "ref/status",
			Kind:   jobs.KindQuery,
			Params: map[string]any{"inventory_only": true},
		})
		if err != nil {
			t.Fatalf("Submit: %v", err)
		}
		deadline := time.Now().Add(30 * time.Second)
		for time.Now().Before(deadline) {
			cur, gerr := mgr.Get(snap.ID())
			if gerr == nil && cur != nil && cur.Done() {
				rec := cur.Record()
				if cur.Status() != jobs.StatusSucceeded {
					t.Fatalf("job failed (%s): %+v", cur.Status(), rec.Error)
				}
				raw, _ := json.Marshal(rec.Result)
				return string(raw)
			}
			time.Sleep(50 * time.Millisecond)
		}
		t.Fatalf("timed out waiting for ref/status job")
		return ""
	}

	outA := runStatus(wsA, "")
	if !strings.Contains(outA, refA) {
		t.Fatalf("workspace A worker result did not use workspace A ref %q: %s", refA, outA)
	}
	outB := runStatus(wsB, "")
	if !strings.Contains(outB, legacyRef) {
		t.Fatalf("workspace B worker result did not inherit legacy ref %q: %s", legacyRef, outB)
	}
	outExplicit := runStatus(wsA, explicitCfg)
	if !strings.Contains(outExplicit, refExplicit) || strings.Contains(outExplicit, refA) {
		t.Fatalf("explicit config worker result did not isolate to %q: %s", refExplicit, outExplicit)
	}
}

func mustJSON(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}
