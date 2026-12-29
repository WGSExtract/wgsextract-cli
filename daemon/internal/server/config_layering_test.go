package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func TestWorkingCopySettingsRejectIntegerOverflow(t *testing.T) {
	for _, key := range []string{"working_copy_idle_hours", "working_copy_max_size"} {
		for _, value := range []float64{1 << 63, 1e20} {
			if validSettingValue(key, value) {
				t.Errorf("accepted %s=%g, which cannot be stored as an int64", key, value)
			}
		}
		if !validSettingValue(key, 0.5) || !validSettingValue(key, float64(1<<63-1024)) {
			t.Errorf("%s rejected a representable setting", key)
		}
	}
}

func setupIsolatedLegacyPath(t *testing.T, home string) string {
	t.Helper()
	t.Setenv("HOME", home)
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, ".config", "wgsextract", "config.toml")
	case "windows":
		t.Setenv("USERPROFILE", home)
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
	defaultMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:    t.TempDir(),
		ConfigPath: "",
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer defaultMgr.Close(t.Context())
	if got := defaultMgr.ConfigPath(); got != "" {
		t.Fatalf("default Manager.ConfigPath() = %q, want empty", got)
	}

	explicitMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:    t.TempDir(),
		ConfigPath: explicitCfg,
	}))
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
	owner := buildTestWorkspaceLease(t)
	layers := []string{legacyCfg, wsCfg}
	probes := 0
	probeFn := func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
		probes++
		return referenceProbeSnapshot{
			StatusJSON: json.RawMessage(`{"ok":true}`),
			Paths:      extractReferenceWatchedPathsWithLayers(layers, json.RawMessage(`{}`)),
		}, nil
	}

	if _, herr := cache.getOrProbeLayers(context.Background(), owner, layers, false, probeFn); herr != nil {
		t.Fatalf("first probe failed: %v", herr)
	}
	if _, herr := cache.getOrProbeLayers(context.Background(), owner, layers, false, probeFn); herr != nil {
		t.Fatalf("cached probe failed: %v", herr)
	}
	waitReferenceConfirmation(t, cache)
	if probes != 2 {
		t.Fatalf("expected cold probe and background confirmation before legacy edit, got %d", probes)
	}

	// Edit inherited legacy config (different size + future mtime).
	if err := os.WriteFile(legacyCfg, []byte("reference_library = \"/ref/version-two\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(legacyCfg, future, future)

	if _, herr := cache.getOrProbeLayers(context.Background(), owner, layers, false, probeFn); herr != nil {
		t.Fatalf("post-edit probe failed: %v", herr)
	}
	if probes != 3 {
		t.Fatalf("expected cache invalidation after legacy config edit (probes=3), got %d", probes)
	}
}

func Test2753DaemonToWorkerDistinctWorkspacesAndExplicitConfig(t *testing.T) {
	pyBin := strings.TrimSpace(os.Getenv("WGSE_PYTHON"))
	if pyBin == "" {
		var err error
		pyBin, err = testruntime.Python(t, "python3", "python")
		if err != nil {
			t.Skip("python interpreter unavailable")
		}
	}

	home := realServerTempDir(t)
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
		mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
			JobsDir:           realServerTempDir(t),
			ServerActivityDir: filepath.Join(realServerTempDir(t), "activity"),
			WorkspaceDir:      wsDir,
			ConfigPath:        cfgPath,
			Allowed:           []string{home},
			Spawner:           spawner,
		}))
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
				return extractRefLibPathFromJobResult(t, rec.Result)
			}
			time.Sleep(50 * time.Millisecond)
		}
		t.Fatalf("timed out waiting for ref/status job")
		return ""
	}

	gotA := runStatus(wsA, "")
	if filepath.Clean(gotA) != filepath.Clean(refA) {
		t.Fatalf("workspace A worker referenceLibrary.path = %q, want %q", gotA, refA)
	}
	gotB := runStatus(wsB, "")
	if filepath.Clean(gotB) != filepath.Clean(legacyRef) {
		t.Fatalf("workspace B worker referenceLibrary.path = %q, want %q", gotB, legacyRef)
	}
	gotExplicit := runStatus(wsA, explicitCfg)
	if filepath.Clean(gotExplicit) != filepath.Clean(refExplicit) {
		t.Fatalf("explicit config worker referenceLibrary.path = %q, want %q", gotExplicit, refExplicit)
	}
}

func extractRefLibPathFromJobResult(t *testing.T, result any) string {
	t.Helper()
	raw, err := json.Marshal(result)
	if err != nil {
		t.Fatalf("marshal job result: %v", err)
	}
	var env struct {
		ReferenceLibrary *struct {
			Path string `json:"path"`
		} `json:"referenceLibrary"`
		Details *struct {
			ReferenceLibrary *struct {
				Path string `json:"path"`
			} `json:"referenceLibrary"`
		} `json:"details"`
		Data *struct {
			ReferenceLibrary *struct {
				Path string `json:"path"`
			} `json:"referenceLibrary"`
		} `json:"data"`
	}
	if err := json.Unmarshal(raw, &env); err != nil {
		t.Fatalf("unmarshal job result %s: %v", string(raw), err)
	}
	switch {
	case env.Details != nil && env.Details.ReferenceLibrary != nil && env.Details.ReferenceLibrary.Path != "":
		return env.Details.ReferenceLibrary.Path
	case env.ReferenceLibrary != nil && env.ReferenceLibrary.Path != "":
		return env.ReferenceLibrary.Path
	case env.Data != nil && env.Data.ReferenceLibrary != nil && env.Data.ReferenceLibrary.Path != "":
		return env.Data.ReferenceLibrary.Path
	default:
		t.Fatalf("referenceLibrary.path missing in job result: %s", string(raw))
		return ""
	}
}

func Test2753StartupAndSettingsWithoutConfigOrWorkspaceFlags(t *testing.T) {
	home := t.TempDir()
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	// Point WGSEXTRACT_GUI_APP_DATA at a custom moved workspace record.
	appData := filepath.Join(home, "desktop-app-data")
	movedWS := filepath.Join(home, "moved-workspace")
	for _, dir := range []string{appData, movedWS} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("WGSEXTRACT_GUI_APP_DATA", appData)
	settingsJSON := map[string]any{
		"usersWorkspaces": map[string]any{
			"wgs-extract": movedWS,
		},
	}
	rawSettings, err := json.Marshal(settingsJSON)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appData, "settings.json"), rawSettings, 0o600); err != nil {
		t.Fatal(err)
	}

	if err := os.WriteFile(legacyCfg, []byte("reference_library = \"/legacy/ref\"\ntemp_directory = \"/legacy/tmp\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	movedCfg := filepath.Join(movedWS, "config.toml")
	if err := os.WriteFile(movedCfg, []byte("temp_directory = \"/moved/tmp\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. LoadEffectiveStartupConfig with neither ExplicitConfigFile nor WorkspaceDir.
	doc, primary, err := LoadEffectiveStartupConfig(StartupConfigOptions{})
	if err != nil {
		t.Fatalf("LoadEffectiveStartupConfig failed: %v", err)
	}
	if primary != movedCfg {
		t.Fatalf("startup primary = %q, want moved workspace config %q", primary, movedCfg)
	}
	if doc["temp_directory"] != "/moved/tmp" {
		t.Fatalf("startup temp_directory = %v, want /moved/tmp", doc["temp_directory"])
	}
	if doc["reference_library"] != "/legacy/ref" {
		t.Fatalf("startup reference_library = %v, want /legacy/ref", doc["reference_library"])
	}

	// 2. Server with neither ConfigFilePath nor WorkspaceDir matches startup and Python.
	srv, err := New(Config{
		APIToken:          testDesktopToken,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	if got := srv.ActiveConfigFilePath(); got != movedCfg {
		t.Fatalf("ActiveConfigFilePath() = %q, want %q", got, movedCfg)
	}
	layers := srv.effectiveConfigLayerPaths()
	if len(layers) != 2 || layers[0] != legacyCfg || layers[1] != movedCfg {
		t.Fatalf("effectiveConfigLayerPaths() = %v, want [%q %q]", layers, legacyCfg, movedCfg)
	}

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	resp, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200 (%v)", resp.StatusCode, body)
	}
	values, _ := body["values"].(map[string]any)
	if values["temp_directory"] != "/moved/tmp" {
		t.Fatalf("Settings temp_directory = %v, want /moved/tmp", values["temp_directory"])
	}
	if values["reference_library"] != "/legacy/ref" {
		t.Fatalf("Settings reference_library = %v, want /legacy/ref", values["reference_library"])
	}
}

func Test2753DefaultUsersWorkspacePrefersStandardGuiDirWithoutAppDataEnv(t *testing.T) {
	home := t.TempDir()
	setupIsolatedLegacyPath(t, home)
	t.Setenv("WGSEXTRACT_GUI_APP_DATA", "")
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "")

	var appBase string
	switch runtime.GOOS {
	case "darwin":
		appBase = filepath.Join(home, "Library", "Application Support")
	case "windows":
		appBase = filepath.Join(home, "AppData", "Local")
		t.Setenv("LOCALAPPDATA", appBase)
	default:
		appBase = filepath.Join(home, ".local", "share")
		t.Setenv("XDG_DATA_HOME", appBase)
	}

	stdDir := filepath.Join(appBase, "WGSExtract-gui")
	devDir := filepath.Join(appBase, "WGSExtract-gui-dev")
	legacyAppDir := filepath.Join(appBase, "dev.guiforcli.web.embed.wgsextract")
	stdWS := filepath.Join(home, "std-workspace")
	devWS := filepath.Join(home, "dev-workspace")
	legacyWS := filepath.Join(home, "legacy-app-workspace")
	for _, dir := range []string{stdDir, devDir, legacyAppDir, stdWS, devWS, legacyWS} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	writeSettings := func(dir, ws string) {
		raw, err := json.Marshal(map[string]any{
			"usersWorkspaces": map[string]any{"wgs-extract": ws},
		})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "settings.json"), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	writeSettings(devDir, devWS)
	writeSettings(legacyAppDir, legacyWS)
	writeSettings(stdDir, stdWS)

	if got := DefaultUsersWorkspaceDir(""); got != stdWS {
		t.Fatalf("DefaultUsersWorkspaceDir(\"\") = %q, want standard WGSExtract-gui workspace %q (not dev %q or legacy %q)", got, stdWS, devWS, legacyWS)
	}

	// Dev-only fallback: when WGSExtract-gui/settings.json is absent, WGSExtract-gui-dev/settings.json is used before legacy.
	if err := os.Remove(filepath.Join(stdDir, "settings.json")); err != nil {
		t.Fatal(err)
	}
	if got := DefaultUsersWorkspaceDir(""); got != devWS {
		t.Fatalf("dev-only DefaultUsersWorkspaceDir(\"\") = %q, want WGSExtract-gui-dev workspace %q", got, devWS)
	}
}

func Test2753SymlinkedWorkspaceToMachineConfigNeverAppliesMachineTwice(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX symlink test")
	}
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	machineCfg := filepath.Join(t.TempDir(), "machine-config.toml")
	if err := os.WriteFile(machineCfg, []byte("use_type = \"commercial\"\ntemp_directory = \"/machine/tmp\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("use_type = \"academic\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.Symlink(machineCfg, wsCfg); err != nil {
		t.Fatal(err)
	}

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

	layers := srv.effectiveConfigLayerPaths()
	if len(layers) != 2 || layers[0] != machineCfg || layers[1] != legacyCfg {
		t.Fatalf("effectiveConfigLayerPaths() = %v, want deduplicated [%q %q]", layers, machineCfg, legacyCfg)
	}
	doc, err := srv.readEffectiveConfigTOMLDoc(wsCfg)
	if err != nil {
		t.Fatalf("readEffectiveConfigTOMLDoc: %v", err)
	}
	// Legacy must win over machine rather than machine being applied twice on top.
	if doc["use_type"] != "academic" {
		t.Fatalf("use_type = %v, want academic (machine must not override legacy via symlink duplication)", doc["use_type"])
	}
	if doc["temp_directory"] != "/machine/tmp" {
		t.Fatalf("temp_directory = %v, want /machine/tmp from machine layer", doc["temp_directory"])
	}
}

func Test2753LiveServerReplacesShadowedLegacyRootWhenSettingsOverrides(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	baseDir := filepath.Join(home, "allowed-base")
	legacyRef := filepath.Join(home, "legacy-ref")
	wsRef := filepath.Join(home, "ws-ref")
	for _, dir := range []string{wsDir, baseDir, legacyRef, wsRef} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("reference_library = "+mustJSON(t, legacyRef)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:      t.TempDir(),
		WorkspaceDir: wsDir,
		Allowed:      MergeAllowedRoots([]string{baseDir}, []string{legacyRef}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		NativeJobManager:  mgr,
		PreflightAllowed:  []string{baseDir},
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// Before override: live server allows baseDir + inherited legacyRef.
	beforeOwner := acquireTestWorkspace(t, srv)
	before := srv.effectiveNativeAllowedRoots(beforeOwner.mustSnapshot())
	beforeOwner.Release()
	if !slices.Contains(before, filepath.Clean(legacyRef)) {
		t.Fatalf("before save, expected legacyRef %q in %v", legacyRef, before)
	}

	// Override reference_library through Desktop Settings on the SAME live server.
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	resp, settingsBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	resp, saveBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"reference_library": wsRef},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}

	// After override: BOTH effective preflight roots and live NativeJobManager roots
	// must include wsRef and must NOT retain the shadowed legacyRef.
	after := srv.effectiveNativeAllowedRoots(acquireTestWorkspace(t, srv).mustSnapshot())
	if !slices.Contains(after, filepath.Clean(wsRef)) {
		t.Fatalf("after save, expected wsRef %q in %v", wsRef, after)
	}
	if slices.Contains(after, filepath.Clean(legacyRef)) {
		t.Fatalf("after save, shadowed legacyRef %q must be replaced, got %v", legacyRef, after)
	}
	mgrAllowed := mgr.Allowed()
	if !slices.Contains(mgrAllowed, filepath.Clean(wsRef)) {
		t.Fatalf("live manager Allowed() missing wsRef %q: %v", wsRef, mgrAllowed)
	}
	if slices.Contains(mgrAllowed, filepath.Clean(legacyRef)) {
		t.Fatalf("live manager Allowed() retained shadowed legacyRef %q: %v", legacyRef, mgrAllowed)
	}
}

func Test2753LiveServerNilPreflightAllowedAndMCPRefreshOnSettingsOverride(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	baseDir := filepath.Join(home, "allowed-base")
	legacyRef := filepath.Join(home, "legacy-ref")
	wsRef := filepath.Join(home, "ws-ref")
	for _, dir := range []string{wsDir, baseDir, legacyRef, wsRef} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("reference_library = "+mustJSON(t, legacyRef)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	nativeMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:      t.TempDir(),
		WorkspaceDir: wsDir,
		Allowed:      []string{baseDir},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer nativeMgr.Close(context.Background())

	mcpMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:      t.TempDir(),
		WorkspaceDir: wsDir,
		Allowed:      []string{baseDir},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mcpMgr.Close(context.Background())

	// PreflightAllowed is intentionally nil: Server must snapshot nativeMgr's
	// original base permissions at init and refresh BOTH nativeMgr and mcpMgr.
	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		NativeJobManager:  nativeMgr,
		MCPJobManager:     mcpMgr,
		MCPEnabled:        true,
		MCPToken:          "mcp-token-distinct-from-desktop-token-1234567890",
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
	// 1. Unrelated Settings save updates both managers to baseDir + legacyRef without polluting base.
	resp, save1 := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"keep_awake": true},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("unrelated POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, save1)
	}
	if !slices.Contains(nativeMgr.Allowed(), filepath.Clean(legacyRef)) || !slices.Contains(mcpMgr.Allowed(), filepath.Clean(legacyRef)) {
		t.Fatalf("after unrelated save, expected legacyRef in both native (%v) and mcp (%v)", nativeMgr.Allowed(), mcpMgr.Allowed())
	}

	// 2. Override reference_library to wsRef: BOTH nativeMgr and mcpMgr must drop legacyRef and gain wsRef.
	resp, save2 := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"reference_library": wsRef},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("override POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, save2)
	}
	for name, allowed := range map[string][]string{
		"nativeMgr": nativeMgr.Allowed(),
		"mcpMgr":    mcpMgr.Allowed(),
	} {
		if !slices.Contains(allowed, filepath.Clean(wsRef)) {
			t.Fatalf("%s Allowed() missing wsRef %q: %v", name, wsRef, allowed)
		}
		if slices.Contains(allowed, filepath.Clean(legacyRef)) {
			t.Fatalf("%s Allowed() retained shadowed legacyRef %q: %v", name, legacyRef, allowed)
		}
		if !slices.Contains(allowed, filepath.Clean(baseDir)) {
			t.Fatalf("%s Allowed() lost baseDir %q: %v", name, baseDir, allowed)
		}
	}
}

func Test2753ApplyAllowedRootsFailsClosedOnEffectiveConfigReadError(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	// Malformed legacy layer makes effective config read fail.
	if err := os.WriteFile(legacyCfg, []byte("server_allowed_paths = [\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("server_allowed_paths = []\n"), 0o600); err != nil {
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

	outcome := srv.applyAllowedRoots(context.Background(), srv.currentWorkspaceGen(), wsCfg)
	if outcome != "failed" {
		t.Fatalf("applyAllowedRoots outcome on malformed effective layer = %q, want \"failed\"", outcome)
	}
	srv.restartStateMu.RLock()
	req := srv.rootsRestartRequired
	failed := srv.rootsRestartFailed
	srv.restartStateMu.RUnlock()
	if !req || !failed {
		t.Fatalf("expected rootsRestartRequired=true and rootsRestartFailed=true, got (%v, %v)", req, failed)
	}

	// Repair the malformed legacy config and retry on the SAME native-only server:
	// must recover and return "applied" instead of getting stuck returning "failed".
	if err := os.WriteFile(legacyCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// #2294 / #2232.4: a retry queued on the admission gate while another owner replaces the
	// workspace must re-check its generation after admission and defer, not apply stale roots.
	staleWS := acquireTestWorkspace(t, srv).mustSnapshot()
	staleWS.admissionGate <- struct{}{}
	gateHeld := true
	defer func() {
		if gateHeld {
			<-staleWS.admissionGate
		}
	}()
	waitingOnGate := make(chan struct{})
	srv.onRestartAdmissionWait = func() { close(waitingOnGate) }
	staleDone := make(chan string, 1)
	go func() { staleDone <- srv.applyAllowedRoots(context.Background(), staleWS.generation, wsCfg) }()
	<-waitingOnGate
	srv.onRestartAdmissionWait = nil
	if _, err := srv.UpdateWorkspace(nil, "", true); err != nil {
		t.Fatal(err)
	}
	<-staleWS.admissionGate
	gateHeld = false
	if got := <-staleDone; got != "deferred" {
		t.Fatalf("restart admitted after a workspace replacement = %q, want \"deferred\"", got)
	}
	retryOutcome := srv.applyAllowedRoots(context.Background(), srv.currentWorkspaceGen(), wsCfg)
	if retryOutcome != "applied" {
		t.Fatalf("retry applyAllowedRoots after repairing config = %q, want \"applied\"", retryOutcome)
	}
	srv.restartStateMu.RLock()
	reqAfter := srv.rootsRestartRequired
	failedAfter := srv.rootsRestartFailed
	srv.restartStateMu.RUnlock()
	if reqAfter || failedAfter {
		t.Fatalf("expected restart flags cleared after retry, got (%v, %v)", reqAfter, failedAfter)
	}
}

func Test2753MCPNonNilEmptyAllowlistPreservedAcrossUnrelatedSettingsSave(t *testing.T) {
	// This test must exercise auto-provisioning rather than inject an MCP manager.
	home := testhome.Isolate(t)
	activity := jobs.DefaultServerActivityDir()
	if rel, err := filepath.Rel(home, activity); err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		t.Fatalf("default activity outside isolated home: %q", activity)
	}
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	setupIsolatedLegacyPath(t, home)
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Server creates its own MCP manager with non-nil empty []string{} (deny-all).
	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		MCPEnabled:        true,
		MCPToken:          "mcp-token-distinct-from-desktop-token-9876543210",
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	before := srv.MCPJobManager().Allowed()
	if before == nil || len(before) != 0 {
		t.Fatalf("initial MCP Allowed() = %#v, want non-nil empty []string{} (deny-all)", before)
	}

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	resp, settingsBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	resp, saveBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"keep_awake": true},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}

	after := srv.MCPJobManager().Allowed()
	if after == nil || len(after) != 0 {
		t.Fatalf("after unrelated Settings save, MCP Allowed() = %#v, want non-nil empty []string{} (deny-all, never nil)", after)
	}
}

func Test2753InitialNilAllowedBaseDoesNotPromoteDerivedRootIntoBase(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	legacyRef := filepath.Join(home, "legacy-ref")
	wsRef := filepath.Join(home, "ws-ref")
	for _, dir := range []string{wsDir, legacyRef, wsRef} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacyCfg, []byte("reference_library = "+mustJSON(t, legacyRef)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// NativeJobManager intentionally starts with nil Allowed() and PreflightAllowed is nil.
	nativeMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:      t.TempDir(),
		WorkspaceDir: wsDir,
		Allowed:      nil,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer nativeMgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		WorkspaceDir:      wsDir,
		NativeJobManager:  nativeMgr,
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
	// 1. Unrelated save derives legacyRef onto nativeMgr.
	resp, save1 := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"keep_awake": true},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("first save = %d, want 200 (%v)", resp.StatusCode, save1)
	}
	if !slices.Contains(nativeMgr.Allowed(), filepath.Clean(legacyRef)) {
		t.Fatalf("after first save, expected legacyRef in %v", nativeMgr.Allowed())
	}

	// 2. Override reference_library to wsRef: must NOT promote legacyRef into base.
	resp, save2 := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   settingsBody["path"],
		"target": settingsBody["target"],
		"values": map[string]any{"reference_library": wsRef},
	}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("second save = %d, want 200 (%v)", resp.StatusCode, save2)
	}
	allowed := nativeMgr.Allowed()
	if !slices.Contains(allowed, filepath.Clean(wsRef)) {
		t.Fatalf("after override, expected wsRef in %v", allowed)
	}
	if slices.Contains(allowed, filepath.Clean(legacyRef)) {
		t.Fatalf("after override, shadowed legacyRef was wrongly promoted into base: %v", allowed)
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

func Test2764RemoteAccessStateDiscoveryAndExplicitConfigIsolation(t *testing.T) {
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}

	fastCrypto := fastTestPasswordCrypto()
	legacyHash, err := fastCrypto.HashPassword("legacy-remote-secret")
	if err != nil {
		t.Fatal(err)
	}
	wsHash, err := fastCrypto.HashPassword("workspace-remote-secret")
	if err != nil {
		t.Fatal(err)
	}
	explicitHash, err := fastCrypto.HashPassword("explicit-remote-secret")
	if err != nil {
		t.Fatal(err)
	}

	legacyTOML := fmt.Sprintf("[server]\nremote_port = 9443\nallowed_hosts = [\"legacy.example.test\"]\n\n[remote_access]\nenabled = true\npassword_hash = %q\n", legacyHash)
	if err := os.WriteFile(legacyCfg, []byte(legacyTOML), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("keep_awake = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Default discovery mode (ConfigFilePath == ""): reads layered legacy + workspace remote state.
	srv1, err := New(Config{
		APIToken:          testDesktopToken,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv1.Close()

	state, err := srv1.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("discovery loadRemoteAccessState failed: %v", err)
	}
	if !state.Enabled || state.PasswordHash != legacyHash || state.RemotePort != 9443 || len(state.AllowedHosts) != 1 || state.AllowedHosts[0] != "legacy.example.test" {
		t.Fatalf("discovery loadRemoteAccessState = %+v, want legacy layered settings", state)
	}

	// 2. Writing remote access in discovery mode persists to workspace config.toml and survives restart.
	if err := srv1.writeRemoteAccessState(true, wsHash); err != nil {
		t.Fatalf("discovery writeRemoteAccessState failed: %v", err)
	}
	srv2, err := New(Config{
		APIToken:          testDesktopToken,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv2.Close()

	restartedState, err := srv2.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("restarted discovery loadRemoteAccessState failed: %v", err)
	}
	if !restartedState.Enabled || restartedState.PasswordHash != wsHash || restartedState.RemotePort != 9443 {
		t.Fatalf("restarted discovery state = %+v, want workspace password_hash + inherited remote_port=9443", restartedState)
	}

	// Disabling in workspace overrides legacy enabled=true even after restart.
	if err := srv2.writeRemoteAccessState(false, ""); err != nil {
		t.Fatalf("discovery disable writeRemoteAccessState failed: %v", err)
	}
	disabledState, err := srv2.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("disabled discovery loadRemoteAccessState failed: %v", err)
	}
	if disabledState.Enabled || disabledState.PasswordHash != "" {
		t.Fatalf("disabled discovery state = %+v, want Enabled=false and empty PasswordHash", disabledState)
	}

	// 3. Explicit --config-file mode isolates strictly to the explicit file (never reads legacy/workspace).
	explicitCfg := filepath.Join(t.TempDir(), "explicit.toml")
	if err := os.WriteFile(explicitCfg, []byte("keep_awake = true\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	explicitSrv, err := New(Config{
		APIToken:           testDesktopToken,
		ConfigFilePath:     explicitCfg,
		ExplicitConfigFile: true,
		DetectNetworkCost:  func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer explicitSrv.Close()

	isolatedState, err := explicitSrv.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("explicit loadRemoteAccessState failed: %v", err)
	}
	if isolatedState.Enabled || isolatedState.PasswordHash != "" || isolatedState.RemotePort != 0 || len(isolatedState.AllowedHosts) != 0 {
		t.Fatalf("explicit mode leaked legacy/workspace remote settings: %+v", isolatedState)
	}
	if err := explicitSrv.writeRemoteAccessState(true, explicitHash); err != nil {
		t.Fatalf("explicit writeRemoteAccessState failed: %v", err)
	}
	explicitLoaded, err := explicitSrv.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("explicit reload failed: %v", err)
	}
	if !explicitLoaded.Enabled || explicitLoaded.PasswordHash != explicitHash {
		t.Fatalf("explicit reload = %+v, want explicitHash", explicitLoaded)
	}
	// Workspace config must remain untouched by explicit write.
	wsAfterExplicit, err := auth.ReadRemoteAccessConfig(wsCfg)
	if err != nil || wsAfterExplicit.Enabled {
		t.Fatalf("workspace config should remain disabled after explicit write, got %+v err=%v", wsAfterExplicit, err)
	}

	// 4. Fail closed on malformed TOML in an active layer (load & write both return error).
	if err := os.WriteFile(wsCfg, []byte("[remote_access\nenabled = true\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := srv2.loadRemoteAccessState(); err == nil {
		t.Fatal("expected loadRemoteAccessState to fail closed on malformed workspace config.toml")
	}
	if err := srv2.writeRemoteAccessState(true, wsHash); err == nil {
		t.Fatal("expected writeRemoteAccessState to fail closed on malformed workspace config.toml")
	}
}

func Test2764RemoteAccessFailsClosedOnUnreadableWorkspaceDir(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("requires non-root POSIX directory permissions")
	}
	home := t.TempDir()
	wsDir := filepath.Join(home, "wgs-extract")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacyCfg := setupIsolatedLegacyPath(t, home)
	if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
		t.Fatal(err)
	}

	fastCrypto := fastTestPasswordCrypto()
	legacyHash, err := fastCrypto.HashPassword("legacy-remote-secret")
	if err != nil {
		t.Fatal(err)
	}
	newHash, err := fastCrypto.HashPassword("new-remote-secret")
	if err != nil {
		t.Fatal(err)
	}

	legacyTOML := fmt.Sprintf("[remote_access]\nenabled = true\npassword_hash = %q\n", legacyHash)
	if err := os.WriteFile(legacyCfg, []byte(legacyTOML), 0o600); err != nil {
		t.Fatal(err)
	}
	wsCfg := filepath.Join(wsDir, "config.toml")
	if err := os.WriteFile(wsCfg, []byte("[remote_access]\nenabled = false\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:          testDesktopToken,
		DetectNetworkCost: func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// Make workspace directory unreadable so os.Stat(wsCfg) returns EACCES (not ErrNotExist).
	if err := os.Chmod(wsDir, 0o000); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(wsDir, 0o700) })

	cfg, err := srv.loadRemoteAccessState()
	if err == nil {
		t.Fatalf("expected loadRemoteAccessState error on unreadable workspace dir, got cfg=%+v", cfg)
	}
	if cfg.Enabled {
		t.Fatalf("remote access must fail closed on unreadable workspace dir, never fall back to legacy enabled=true")
	}

	if err := srv.writeRemoteAccessState(true, newHash); err == nil {
		t.Fatal("expected writeRemoteAccessState error on unreadable workspace dir")
	}
	// Legacy config must not have been overwritten when workspace dir was unreadable.
	legacyAfter, lerr := auth.ReadRemoteAccessConfig(legacyCfg)
	if lerr != nil || legacyAfter.PasswordHash != legacyHash {
		t.Fatalf("legacy config was modified during failed write: %+v err=%v", legacyAfter, lerr)
	}

	// Once workspace directory is readable again, disabled workspace config takes effect cleanly.
	if err := os.Chmod(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	recovered, err := srv.loadRemoteAccessState()
	if err != nil {
		t.Fatalf("loadRemoteAccessState after restoring permissions failed: %v", err)
	}
	if recovered.Enabled {
		t.Fatalf("expected disabled remote access after restoring workspace permissions, got %+v", recovered)
	}
}
