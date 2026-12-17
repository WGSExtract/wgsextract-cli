package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestUseTypeSettingsSaveAndEnforcementRoutes(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(cfgPath, []byte(""), 0o600); err != nil {
		t.Fatal(err)
	}
	appSettingsFile := filepath.Join(tmp, "settings.json")
	if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var opened []string
	launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		opened = append(opened, strings.Join(cmd.Args, " "))
		return nil
	}

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		ConfigFilePath:      cfgPath,
		AppSettingsFilePath: appSettingsFile,
		OpenerLauncher:      launcher,
		DetectNetworkCost:   func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Default use_type is personal.
	resp, settingsBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	values, _ := settingsBody["values"].(map[string]any)
	if values["use_type"] != "personal" {
		t.Fatalf("default use_type = %v, want personal", values["use_type"])
	}
	pathStr, _ := settingsBody["path"].(string)
	targetStr, _ := settingsBody["target"].(string)

	// 2. Invalid use_type rejected by /api/next/settings/save.
	resp, _ = doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   pathStr,
		"target": targetStr,
		"values": map[string]any{"use_type": "enterprise"},
	}, desktopHdr)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("invalid use_type save = %d, want 400", resp.StatusCode)
	}

	// 3. Valid use_type="commercial" persists to config.toml.
	resp, saveBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   pathStr,
		"target": targetStr,
		"values": map[string]any{"use_type": "commercial"},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save commercial use_type = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}
	savedValues, _ := saveBody["values"].(map[string]any)
	if savedValues["use_type"] != "commercial" {
		t.Fatalf("saved use_type = %v, want commercial", savedValues["use_type"])
	}
	rawCfg, err := os.ReadFile(cfgPath)
	if err != nil || !strings.Contains(string(rawCfg), `use_type = 'commercial'`) && !strings.Contains(string(rawCfg), `use_type = "commercial"`) {
		t.Fatalf("config.toml missing use_type=commercial: %q (%v)", string(rawCfg), err)
	}

	// 4. /api/gene/iobio/open refuses commercial use with HTTP 403 + Frameshift Genomics licence & URL.
	resp, iobioErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
		"consentVersion": geneIobioConsentVer,
		"gene":           "BRCA1",
		"build":          "hg38",
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("gene.iobio under commercial = %d, want 403 (%v)", resp.StatusCode, iobioErr)
	}
	if iobioErr["code"] != "use_type_disallowed" {
		t.Fatalf("gene.iobio error code = %v, want use_type_disallowed", iobioErr["code"])
	}
	errMsg, _ := iobioErr["error"].(string)
	if !strings.Contains(errMsg, "Frameshift Genomics") || !strings.Contains(errMsg, "https://gene.iobio.io/") {
		t.Fatalf("gene.iobio refusal missing licence/URL: %q", errMsg)
	}
	if len(opened) != 0 {
		t.Fatalf("gene.iobio should not have opened browser under commercial use: %v", opened)
	}

	// 5. /api/next/references/download refuses restricted resource (cadd) with HTTP 403 + licence & URL.
	resp, dlErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/references/download", map[string]any{
		"kind": "resource",
		"id":   "cadd",
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("cadd download under commercial = %d, want 403 (%v)", resp.StatusCode, dlErr)
	}
	if dlErr["code"] != "use_type_disallowed" {
		t.Fatalf("cadd download error code = %v, want use_type_disallowed", dlErr["code"])
	}
	dlMsg, _ := dlErr["error"].(string)
	if !strings.Contains(dlMsg, "https://cadd.gs.washington.edu/license") {
		t.Fatalf("cadd refusal missing terms URL: %q", dlMsg)
	}

	// 6. Unrestricted resource (clinvar) is NOT blocked by use_type (reaches backend check -> 503).
	resp, clinvarErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/references/download", map[string]any{
		"kind": "resource",
		"id":   "clinvar",
	}, desktopHdr)
	if resp.StatusCode == http.StatusForbidden || clinvarErr["code"] == "use_type_disallowed" {
		t.Fatalf("unrestricted clinvar should not be refused for commercial use: %d %v", resp.StatusCode, clinvarErr)
	}

	// 7. Switching back to academic allows gene.iobio handoff.
	resp, _ = doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":   pathStr,
		"target": targetStr,
		"values": map[string]any{"use_type": "academic"},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save academic use_type = %d, want 200", resp.StatusCode)
	}
	resp, _ = doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
		"consentVersion": geneIobioConsentVer,
		"gene":           "BRCA1",
		"build":          "hg38",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("gene.iobio under academic = %d, want 200", resp.StatusCode)
	}
	if len(opened) != 1 || !strings.Contains(opened[0], "https://gene.iobio.io/?build=GRCh38&gene=BRCA1") {
		t.Fatalf("expected gene.iobio to open under academic use, got %v", opened)
	}
}

func TestUseTypeFailClosedOnMalformedOrInvalidConfig(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "config.toml")
	appSettingsFile := filepath.Join(tmp, "settings.json")
	if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var opened []string
	launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		opened = append(opened, strings.Join(cmd.Args, " "))
		return nil
	}
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		ConfigFilePath:      cfgPath,
		AppSettingsFilePath: appSettingsFile,
		OpenerLauncher:      launcher,
		DetectNetworkCost:   func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	for _, tc := range []struct {
		name    string
		content string
	}{
		{"malformed TOML", "use_type = [unclosed\n"},
		{"non-string use_type", "use_type = 42\n"},
		{"unknown use_type", "use_type = \"enterprise\"\n"},
		{"empty use_type", "use_type = \"\"\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.WriteFile(cfgPath, []byte(tc.content), 0o600); err != nil {
				t.Fatal(err)
			}
			resp, errBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
				"consentVersion": geneIobioConsentVer,
				"gene":           "BRCA1",
				"build":          "hg38",
			}, desktopHdr)
			if resp.StatusCode != http.StatusInternalServerError || errBody["code"] != "config_read_failed" {
				t.Fatalf("%s gene.iobio = (%d, %v), want (500, config_read_failed)", tc.name, resp.StatusCode, errBody)
			}
			resp, dlErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/references/download", map[string]any{
				"kind": "resource",
				"id":   "cadd",
			}, desktopHdr)
			if resp.StatusCode != http.StatusInternalServerError || dlErr["code"] != "config_read_failed" {
				t.Fatalf("%s cadd download = (%d, %v), want (500, config_read_failed)", tc.name, resp.StatusCode, dlErr)
			}
		})
	}
	if len(opened) != 0 {
		t.Fatalf("browser must never open when config is malformed/invalid: %v", opened)
	}
}

func TestUseTypeOverlaysMachineWideCommercialDefault(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	machineCfg := filepath.Join(tmp, "machine-config.toml")
	userCfg := filepath.Join(tmp, "user-config.toml")
	if err := os.WriteFile(machineCfg, []byte("use_type = \"commercial\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	appSettingsFile := filepath.Join(tmp, "settings.json")
	if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var opened []string
	launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		opened = append(opened, strings.Join(cmd.Args, " "))
		return nil
	}
	srv, err := New(Config{
		APIToken:              testDesktopToken,
		ConfigFilePath:        userCfg,
		MachineConfigFilePath: machineCfg,
		AppSettingsFilePath:   appSettingsFile,
		OpenerLauncher:        launcher,
		DetectNetworkCost:     func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. With no user config.toml, machine-wide commercial default applies everywhere.
	resp, settingsBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	values, _ := settingsBody["values"].(map[string]any)
	if values["use_type"] != "commercial" {
		t.Fatalf("effective use_type = %v, want commercial from machine default", values["use_type"])
	}
	resp, iobioErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
		"consentVersion": geneIobioConsentVer,
		"gene":           "BRCA1",
		"build":          "hg38",
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden || iobioErr["code"] != "use_type_disallowed" {
		t.Fatalf("gene.iobio under machine commercial default = (%d, %v), want (403, use_type_disallowed)", resp.StatusCode, iobioErr)
	}
	resp, dlErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/references/download", map[string]any{
		"kind": "resource",
		"id":   "cadd",
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden || dlErr["code"] != "use_type_disallowed" {
		t.Fatalf("cadd download under machine commercial default = (%d, %v), want (403, use_type_disallowed)", resp.StatusCode, dlErr)
	}

	// 2. Explicit user override to academic overrides machine default and allows gene.iobio.
	if err := os.WriteFile(userCfg, []byte("use_type = \"academic\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	resp, _ = doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
		"consentVersion": geneIobioConsentVer,
		"gene":           "BRCA1",
		"build":          "hg38",
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("gene.iobio with user academic override = %d, want 200", resp.StatusCode)
	}
	if len(opened) != 1 {
		t.Fatalf("expected 1 browser open after academic override, got %v", opened)
	}
}

func TestUseTypeDiscoversMachineInstallFromActiveCLIRoot(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	guiResources := filepath.Join(tmp, "gui-app", "gui", "resources")
	if err := os.MkdirAll(guiResources, 0o755); err != nil {
		t.Fatal(err)
	}
	cliRoot := filepath.Join(tmp, "cli-install")
	pyDir := filepath.Join(cliRoot, ".pixi", "envs", "default", "bin")
	if err := os.MkdirAll(pyDir, 0o755); err != nil {
		t.Fatal(err)
	}
	pyBin := filepath.Join(pyDir, "python")
	if err := os.WriteFile(pyBin, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	machineData := filepath.Join(tmp, "machine-data")
	if err := os.MkdirAll(machineData, 0o755); err != nil {
		t.Fatal(err)
	}
	installRecord := "scope = \"machine\"\ndata_root = " + "\"" + filepath.ToSlash(machineData) + "\"\n"
	if err := os.WriteFile(filepath.Join(cliRoot, "install.toml"), []byte(installRecord), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(machineData, "config.toml"), []byte("use_type = \"commercial\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	userCfg := filepath.Join(tmp, "user-config.toml")
	appSettingsFile := filepath.Join(tmp, "settings.json")
	if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Do NOT set MachineConfigFilePath: verify discovery finds cliRoot/install.toml
	// from PythonExecutable even when RepoResourcesDir points to a separate GUI root!
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		ConfigFilePath:      userCfg,
		RepoResourcesDir:    guiResources,
		PythonExecutable:    pyBin,
		AppSettingsFilePath: appSettingsFile,
		DetectNetworkCost:   func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, settingsBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	values, _ := settingsBody["values"].(map[string]any)
	if values["use_type"] != "commercial" {
		t.Fatalf("discovered effective use_type = %v, want commercial", values["use_type"])
	}
	resp, iobioErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
		"consentVersion": geneIobioConsentVer,
		"gene":           "BRCA1",
		"build":          "hg38",
	}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden || iobioErr["code"] != "use_type_disallowed" {
		t.Fatalf("gene.iobio via CLI install.toml discovery = (%d, %v), want (403, use_type_disallowed)", resp.StatusCode, iobioErr)
	}
}

func TestSettingsSavePreservesMachineDefaultsAndChecksMergedExpected(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	machineCfg := filepath.Join(tmp, "machine-config.toml")
	userCfg := filepath.Join(tmp, "user-config.toml")
	machineOut := filepath.Join(tmp, "machine-out")
	userOut := filepath.Join(tmp, "user-out")
	machineContent := "use_type = \"commercial\"\noutput_directory = \"" + filepath.ToSlash(machineOut) + "\"\n"
	if err := os.WriteFile(machineCfg, []byte(machineContent), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(userCfg, []byte(""), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:              testDesktopToken,
		ConfigFilePath:        userCfg,
		MachineConfigFilePath: machineCfg,
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := ts.Client()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, settingsBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	pathStr, _ := settingsBody["path"].(string)
	targetStr, _ := settingsBody["target"].(string)

	// 1. Stale expected value against machine-inherited use_type returns 409 workspaceMoveStale.
	resp, staleErr := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":     pathStr,
		"target":   targetStr,
		"expected": map[string]any{"use_type": "personal"},
		"values":   map[string]any{"use_type": "academic"},
	}, desktopHdr)
	if resp.StatusCode != http.StatusConflict || staleErr["code"] != "workspaceMoveStale" {
		t.Fatalf("stale expected against machine default = (%d, %v), want (409, workspaceMoveStale)", resp.StatusCode, staleErr)
	}

	// 2. Saving output_directory with machine-inherited expected succeeds, returns effective merged
	//    values (keeping use_type=commercial), and writes ONLY output_directory to user config.toml.
	resp, saveBody := doJSON(t, client, http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":     pathStr,
		"target":   targetStr,
		"expected": map[string]any{"output_directory": filepath.ToSlash(machineOut)},
		"values":   map[string]any{"output_directory": filepath.ToSlash(userOut)},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save with machine-inherited expected = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}
	savedValues, _ := saveBody["values"].(map[string]any)
	if savedValues["output_directory"] != filepath.ToSlash(userOut) {
		t.Fatalf("saved output_directory = %v, want %s", savedValues["output_directory"], filepath.ToSlash(userOut))
	}
	if savedValues["use_type"] != "commercial" {
		t.Fatalf("merged response lost machine-inherited use_type: got %v, want commercial", savedValues["use_type"])
	}
	rawUserCfg, err := os.ReadFile(userCfg)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(rawUserCfg), "use_type") {
		t.Fatalf("user config.toml must not persist untouched machine default use_type: %q", string(rawUserCfg))
	}
	if !strings.Contains(string(rawUserCfg), "output_directory") {
		t.Fatalf("user config.toml missing saved output_directory override: %q", string(rawUserCfg))
	}
}

func TestUseTypeDefaultRuntimeDiscoveryAndPerUserCLIIsolation(t *testing.T) {
	// 1. Default runtime discovery (no PythonExecutable, no AppSupportDir, no MachineConfigFilePath).
	t.Run("default runtime discovery", func(t *testing.T) {
		tmp := t.TempDir()
		t.Setenv("WGSEXTRACT_CLI_ROOT", "")
		t.Setenv("WGSEXTRACT_APP_DIR", "")
		t.Setenv("XDG_DATA_HOME", tmp)
		t.Setenv("LOCALAPPDATA", tmp)
		t.Setenv("HOME", tmp)
		t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "wgse-default-runtime-test")

		supportDir := runner.AppSupportDirectory()
		appDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
		pyDir := filepath.Join(appDir, ".pixi", "envs", "default", "bin")
		if err := os.MkdirAll(pyDir, 0o755); err != nil {
			t.Fatal(err)
		}
		pyName := "python"
		if filepath.Separator == '\\' {
			pyDir = filepath.Join(appDir, ".pixi", "envs", "default")
			pyName = "python.exe"
		}
		if err := os.WriteFile(filepath.Join(pyDir, pyName), []byte("#!/bin/sh\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		machineData := filepath.Join(tmp, "machine-data")
		if err := os.MkdirAll(machineData, 0o755); err != nil {
			t.Fatal(err)
		}
		installRecord := "scope = \"machine\"\ndata_root = \"" + filepath.ToSlash(machineData) + "\"\n"
		if err := os.WriteFile(filepath.Join(appDir, "install.toml"), []byte(installRecord), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(machineData, "config.toml"), []byte("use_type = \"commercial\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		userCfg := filepath.Join(tmp, "user-config.toml")
		appSettingsFile := filepath.Join(tmp, "settings.json")
		if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		srv, err := New(Config{
			APIToken:            testDesktopToken,
			ConfigFilePath:      userCfg,
			AppSettingsFilePath: appSettingsFile,
			DetectNetworkCost:   func() string { return "unconstrained" },
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()
		desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

		resp, iobioErr := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
			"consentVersion": geneIobioConsentVer,
			"gene":           "BRCA1",
			"build":          "hg38",
		}, desktopHdr)
		if resp.StatusCode != http.StatusForbidden || iobioErr["code"] != "use_type_disallowed" {
			t.Fatalf("default runtime machine discovery = (%d, %v), want (403, use_type_disallowed)", resp.StatusCode, iobioErr)
		}
	})

	// 1b. Detached Pixi environment whose Python lives outside appDir still finds appDir/install.toml!
	t.Run("detached Pixi environment resolves owning appDir install.toml", func(t *testing.T) {
		tmp := t.TempDir()
		t.Setenv("WGSEXTRACT_CLI_ROOT", "")
		t.Setenv("WGSEXTRACT_APP_DIR", "")
		t.Setenv("XDG_DATA_HOME", tmp)
		t.Setenv("LOCALAPPDATA", tmp)
		t.Setenv("HOME", tmp)
		t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "wgse-detached-pixi-test")

		supportDir := runner.AppSupportDirectory()
		appDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
		if err := os.MkdirAll(filepath.Join(appDir, ".pixi"), 0o755); err != nil {
			t.Fatal(err)
		}
		// Detached Pixi env prefix lives completely outside appDir.
		detachedPrefix := filepath.Join(tmp, "detached-pixi-prefix")
		detachedPyDir := filepath.Join(detachedPrefix, "bin")
		pyName := "python"
		if filepath.Separator == '\\' {
			detachedPyDir = detachedPrefix
			pyName = "python.exe"
		}
		if err := os.MkdirAll(detachedPyDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(detachedPyDir, pyName), []byte("#!/bin/sh\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		activation := `{"prefix":"` + filepath.ToSlash(detachedPrefix) + `"}`
		if err := os.WriteFile(filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), []byte(activation), 0o600); err != nil {
			t.Fatal(err)
		}
		machineData := filepath.Join(tmp, "detached-machine-data")
		if err := os.MkdirAll(machineData, 0o755); err != nil {
			t.Fatal(err)
		}
		installRecord := "scope = \"machine\"\ndata_root = \"" + filepath.ToSlash(machineData) + "\"\n"
		if err := os.WriteFile(filepath.Join(appDir, "install.toml"), []byte(installRecord), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(machineData, "config.toml"), []byte("use_type = \"commercial\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		userCfg := filepath.Join(tmp, "user-config.toml")
		appSettingsFile := filepath.Join(tmp, "settings.json")
		if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		srv, err := New(Config{
			APIToken:            testDesktopToken,
			ConfigFilePath:      userCfg,
			AppSettingsFilePath: appSettingsFile,
			DetectNetworkCost:   func() string { return "unconstrained" },
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()
		desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

		resp, iobioErr := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
			"consentVersion": geneIobioConsentVer,
			"gene":           "BRCA1",
			"build":          "hg38",
		}, desktopHdr)
		if resp.StatusCode != http.StatusForbidden || iobioErr["code"] != "use_type_disallowed" {
			t.Fatalf("detached Pixi machine discovery = (%d, %v), want (403, use_type_disallowed)", resp.StatusCode, iobioErr)
		}

		// 1c. Explicit --python pointing at the same detached Pixi interpreter ALSO resolves appDir/install.toml!
		detachedPy := filepath.Join(detachedPyDir, pyName)
		srvExplicit, err := New(Config{
			APIToken:            testDesktopToken,
			ConfigFilePath:      userCfg,
			PythonExecutable:    detachedPy,
			AppSettingsFilePath: appSettingsFile,
			DetectNetworkCost:   func() string { return "unconstrained" },
		})
		if err != nil {
			t.Fatal(err)
		}
		tsExplicit := httptest.NewServer(srvExplicit.Handler())
		defer tsExplicit.Close()
		resp2, iobioErr2 := doJSON(t, tsExplicit.Client(), http.MethodPost, tsExplicit.URL+"/api/gene/iobio/open", map[string]any{
			"consentVersion": geneIobioConsentVer,
			"gene":           "BRCA1",
			"build":          "hg38",
		}, desktopHdr)
		if resp2.StatusCode != http.StatusForbidden || iobioErr2["code"] != "use_type_disallowed" {
			t.Fatalf("explicit --python detached Pixi discovery = (%d, %v), want (403, use_type_disallowed)", resp2.StatusCode, iobioErr2)
		}

		// 1d. Symlink alias (python3 -> python) in the same detached Pixi env ALSO resolves appDir/install.toml!
		if filepath.Separator != '\\' {
			detachedPy3 := filepath.Join(detachedPyDir, "python3")
			if err := os.Symlink(detachedPy, detachedPy3); err != nil {
				t.Fatal(err)
			}
			srvAlias, err := New(Config{
				APIToken:            testDesktopToken,
				ConfigFilePath:      userCfg,
				PythonExecutable:    detachedPy3,
				AppSettingsFilePath: appSettingsFile,
				DetectNetworkCost:   func() string { return "unconstrained" },
			})
			if err != nil {
				t.Fatal(err)
			}
			tsAlias := httptest.NewServer(srvAlias.Handler())
			defer tsAlias.Close()
			resp3, iobioErr3 := doJSON(t, tsAlias.Client(), http.MethodPost, tsAlias.URL+"/api/gene/iobio/open", map[string]any{
				"consentVersion": geneIobioConsentVer,
				"gene":           "BRCA1",
				"build":          "hg38",
			}, desktopHdr)
			if resp3.StatusCode != http.StatusForbidden || iobioErr3["code"] != "use_type_disallowed" {
				t.Fatalf("symlink alias --python python3 detached Pixi discovery = (%d, %v), want (403, use_type_disallowed)", resp3.StatusCode, iobioErr3)
			}
		}
	})

	// 2. Per-user CLI MUST NOT fall through to an unrelated machine-wide install.
	t.Run("per-user CLI does not inherit unrelated machine install", func(t *testing.T) {
		tmp := t.TempDir()
		unrelatedMachineRoot := filepath.Join(tmp, "unrelated-machine-cli")
		unrelatedMachineData := filepath.Join(tmp, "unrelated-machine-data")
		if err := os.MkdirAll(unrelatedMachineRoot, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(unrelatedMachineData, 0o755); err != nil {
			t.Fatal(err)
		}
		installRecord := "scope = \"machine\"\ndata_root = \"" + filepath.ToSlash(unrelatedMachineData) + "\"\n"
		if err := os.WriteFile(filepath.Join(unrelatedMachineRoot, "install.toml"), []byte(installRecord), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(unrelatedMachineData, "config.toml"), []byte("use_type = \"commercial\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		// Point unrelated env/RepoResourcesDir at the machine install.
		t.Setenv("WGSEXTRACT_CLI_ROOT", unrelatedMachineRoot)

		// Active CLI is a separate per-user Pixi checkout with NO install.toml!
		perUserCLI := filepath.Join(tmp, "per-user-cli")
		perUserPyDir := filepath.Join(perUserCLI, ".pixi", "envs", "default", "bin")
		if err := os.MkdirAll(perUserPyDir, 0o755); err != nil {
			t.Fatal(err)
		}
		perUserPy := filepath.Join(perUserPyDir, "python")
		if err := os.WriteFile(perUserPy, []byte("#!/bin/sh\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		userCfg := filepath.Join(tmp, "user-config.toml")
		appSettingsFile := filepath.Join(tmp, "settings.json")
		if err := os.WriteFile(appSettingsFile, []byte(`{"networkConsent":"accepted","networkMode":"full"}`+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		var opened []string
		launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
			opened = append(opened, strings.Join(cmd.Args, " "))
			return nil
		}
		srv, err := New(Config{
			APIToken:            testDesktopToken,
			ConfigFilePath:      userCfg,
			PythonExecutable:    perUserPy,
			RepoResourcesDir:    filepath.Join(unrelatedMachineRoot, "gui", "resources"),
			AppSettingsFilePath: appSettingsFile,
			OpenerLauncher:      launcher,
			DetectNetworkCost:   func() string { return "unconstrained" },
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()
		desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

		resp, settingsBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
		}
		values, _ := settingsBody["values"].(map[string]any)
		if values["use_type"] != "personal" {
			t.Fatalf("per-user CLI inherited unrelated machine use_type=%v, want personal", values["use_type"])
		}
		resp, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/gene/iobio/open", map[string]any{
			"consentVersion": geneIobioConsentVer,
			"gene":           "BRCA1",
			"build":          "hg38",
		}, desktopHdr)
		if resp.StatusCode != http.StatusOK || len(opened) != 1 {
			t.Fatalf("per-user CLI gene.iobio = (%d, opened=%d), want (200, 1)", resp.StatusCode, len(opened))
		}
	})
}

func TestConfigAliasNormalizationPerLayerBeforeMerging(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	machineCfg := filepath.Join(tmp, "machine-config.toml")
	userCfg := filepath.Join(tmp, "user-config.toml")
	machineOut := filepath.ToSlash(filepath.Join(tmp, "machine-A"))
	userAliasOut := filepath.ToSlash(filepath.Join(tmp, "user-B"))
	userFinalOut := filepath.ToSlash(filepath.Join(tmp, "user-C"))

	if err := os.WriteFile(machineCfg, []byte("output_directory = \""+machineOut+"\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(userCfg, []byte("outdir = \""+userAliasOut+"\"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:              testDesktopToken,
		ConfigFilePath:        userCfg,
		MachineConfigFilePath: machineCfg,
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// User's legacy alias outdir="B" must override machine's canonical output_directory="A".
	resp, settingsBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings = %d, want 200", resp.StatusCode)
	}
	values, _ := settingsBody["values"].(map[string]any)
	if values["output_directory"] != userAliasOut {
		t.Fatalf("merged output_directory = %v, want user alias %q (not machine %q)", values["output_directory"], userAliasOut, machineOut)
	}

	// Saving with expected=userAliasOut succeeds and replaces alias with canonical key.
	pathStr, _ := settingsBody["path"].(string)
	targetStr, _ := settingsBody["target"].(string)
	resp, saveBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings/save", map[string]any{
		"path":     pathStr,
		"target":   targetStr,
		"expected": map[string]any{"output_directory": userAliasOut},
		"values":   map[string]any{"output_directory": userFinalOut},
	}, desktopHdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/save = %d, want 200 (%v)", resp.StatusCode, saveBody)
	}
	savedValues, _ := saveBody["values"].(map[string]any)
	if savedValues["output_directory"] != userFinalOut {
		t.Fatalf("saved output_directory = %v, want %q", savedValues["output_directory"], userFinalOut)
	}

	// Deterministic alias precedence: dataset_library must win over genomes in the same layer.
	for iter := 0; iter < 20; iter++ {
		merged := normalizeConfigAliases(map[string]any{
			"genomes":         "/from/genomes",
			"genome_library":  "/from/genome_library",
			"dataset_library": "/from/dataset_library",
		})
		if merged["mygenomes_library"] != "/from/dataset_library" {
			t.Fatalf("iter %d: mygenomes_library = %v, want /from/dataset_library", iter, merged["mygenomes_library"])
		}
		if _, left := merged["genomes"]; left {
			t.Fatalf("iter %d: stale alias 'genomes' not removed after normalization", iter)
		}
	}
}

func TestDocsOpenAllowsPolicyLicenseTermsURLs(t *testing.T) {
	tmp := t.TempDir()
	var opened []string
	launcher := func(_ context.Context, cmd opener.Command, _ opener.Options) error {
		opened = append(opened, strings.Join(cmd.Args, " "))
		return nil
	}
	srv, err := New(Config{
		APIToken:       testDesktopToken,
		ConfigFilePath: filepath.Join(tmp, "config.toml"),
		OpenerLauncher: launcher,
	})
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	caddURL := defaultDesktopExtraPolicy.Licenses.ResourceLicenses["cadd"].LicenseURL
	resp, _ := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/docs/open", map[string]any{"url": caddURL}, desktopHdr)
	if resp.StatusCode != http.StatusOK || len(opened) != 1 {
		t.Fatalf("POST /api/docs/open(cadd licence) = (%d, opened=%d), want (200, 1)", resp.StatusCode, len(opened))
	}

	resp, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/docs/open", map[string]any{"url": "https://evil.example/license"}, desktopHdr)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("POST /api/docs/open(unlisted URL) = %d, want 400", resp.StatusCode)
	}
}
