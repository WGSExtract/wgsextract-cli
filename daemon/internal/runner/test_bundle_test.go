package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func testScriptCommand(t *testing.T, scriptPath string, extraArgs ...string) CommandSpec {
	t.Helper()
	if runtime.GOOS == "windows" {
		args := append([]string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-File", scriptPath}, extraArgs...)
		return CommandSpec{Executable: "powershell", Arguments: args}
	}
	args := append([]string{scriptPath}, extraArgs...)
	return CommandSpec{Executable: "/bin/sh", Arguments: args}
}

func testPathToolValue(t *testing.T) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		if p, err := exec.LookPath("cmd.exe"); err == nil {
			return p
		}
		return "cmd.exe"
	}
	return "/bin/sh"
}

func TestBundleTestCLIRejectsSharedReportAndLog(t *testing.T) {
	t.Parallel()
	for _, alias := range []string{"same", "hardlink"} {
		t.Run(alias, func(t *testing.T) {
			root := t.TempDir()
			bundle := filepath.Join(root, "bundle")
			createMinimalValidBundle(t, bundle)
			report := filepath.Join(root, "report.json")
			if err := os.WriteFile(report, []byte("original"), 0o600); err != nil {
				t.Fatal(err)
			}
			log := report
			if alias == "hardlink" {
				log = filepath.Join(root, "test.log")
				if err := os.Link(report, log); err != nil {
					t.Skipf("hardlinks unavailable: %v", err)
				}
			}
			var stdout, stderr bytes.Buffer
			code := RunBundleTestCLI(context.Background(), []string{
				"--dry-run", "--action", "run", "--workspace", filepath.Join(root, "workspace"),
				"--report", report, "--log", log, bundle,
			}, &stdout, &stderr, nil)
			got, err := os.ReadFile(report)
			if code == 0 || err != nil || string(got) != "original" {
				t.Fatalf("shared report/log not rejected before truncation: exit=%d, err=%v, stderr=%s", code, err, stderr.String())
			}
		})
	}
}

func TestRunBundleTest_SetupAndActionProgressAndUsersWorkspace(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell fixture test")
	}
	root := t.TempDir()
	bundleRoot := filepath.Join(root, "Bundle")
	workspaceRoot := filepath.Join(root, "Workspace")
	usersRoot := filepath.Join(root, "UsersData")
	if err := os.MkdirAll(filepath.Join(bundleRoot, "scripts"), 0o755); err != nil {
		t.Fatal(err)
	}
	script := "#!/bin/sh\nprintf 'action:%s\\n' \"$1\"\nprintf 'stderr:ok\\n' >&2\nprintf 'user output' > \"$2\"\n"
	if err := os.WriteFile(filepath.Join(bundleRoot, "scripts", "action.sh"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	manifestJSON := map[string]any{
		"id":          "dev.wgsextract-gui.go-bundle-test-fixture",
		"version":     "1.2.3",
		"displayName": "Go Bundle Test Fixture",
		"summary":     "Fixture bundle.",
		"setup": map[string]any{
			"steps": []map[string]any{
				{"id": "sh", "kind": "pathTool", "label": "Find Shell", "value": testPathToolValue(t)},
			},
		},
		"pages": []map[string]any{
			{
				"id":      "main",
				"title":   "Main",
				"summary": "Main page.",
				"sections": []map[string]any{
					{
						"id": "inputs",
						"controls": []map[string]any{
							{"id": "sample", "label": "Sample", "kind": "text"},
						},
						"actions": []map[string]any{
							{
								"id":    "say-hello",
								"title": "Say hello",
								"disabledWhen": []map[string]any{
									{"placeholder": "setupReady", "notEquals": "true"},
								},
								"command": map[string]any{
									"executable": "/bin/sh",
									"arguments":  []string{"{{bundleRoot}}/scripts/action.sh", "{{sample}}", "{{usersWorkspace}}/result.txt"},
								},
							},
						},
					},
				},
			},
		},
	}
	rawManifest, err := json.Marshal(manifestJSON)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleRoot, "manifest.json"), rawManifest, 0o644); err != nil {
		t.Fatal(err)
	}

	dryReport, dryErr := RunBundleTest(context.Background(), bundleRoot, BundleTestPlan{
		Inputs: &BundleTestInputs{FieldValues: BundleTestStringMap{"sample": "Ada"}},
		Steps:  []BundleTestStep{{Kind: "setup"}, {Kind: "action", ActionID: "say-hello"}},
	}, BundleTestOptions{WorkspaceDir: filepath.Join(root, "DryWorkspace"), UsersWorkspaceDir: usersRoot, AppDataDir: filepath.Join(root, "DryAppData"), DryRun: true})
	if dryErr != nil || dryReport.Status == "failed" {
		t.Fatalf("dry setup did not enable action: %+v %v", dryReport, dryErr)
	}

	var events []BundleTestEvent
	report, err := RunBundleTest(context.Background(), bundleRoot, BundleTestPlan{
		Name: "go smoke",
		Inputs: &BundleTestInputs{
			FieldValues: BundleTestStringMap{"sample": "Ada"},
		},
		Steps: []BundleTestStep{
			{Kind: "setup"},
			{Kind: "action", ActionID: "say-hello", RequiredOutput: []string{"action:Ada"}, ForbiddenOutput: []string{"boom"}},
		},
	}, BundleTestOptions{
		WorkspaceDir:      workspaceRoot,
		UsersWorkspaceDir: usersRoot,
		AppDataDir:        filepath.Join(root, "AppData"),
		ProgressHandler:   func(ev BundleTestEvent) { events = append(events, ev) },
	})
	if err != nil {
		t.Fatalf("RunBundleTest: %v", err)
	}
	if report.Status != "passed" {
		t.Fatalf("expected passed, got %s (steps=%+v)", report.Status, report.Steps)
	}
	if report.Summary.Total != 2 || report.Summary.Passed != 2 || report.Summary.Failed != 0 {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
	if !strings.Contains(report.Steps[0].Output, "Find Shell") {
		t.Fatalf("expected setup output to contain Find Shell, got %q", report.Steps[0].Output)
	}
	if !strings.Contains(report.Steps[1].Output, "action:Ada\n") || !strings.Contains(report.Steps[1].Output, "stderr:ok\n") {
		t.Fatalf("unexpected action output: %q", report.Steps[1].Output)
	}
	gotUserFile, err := os.ReadFile(filepath.Join(usersRoot, "result.txt"))
	if err != nil {
		t.Fatalf("expected usersWorkspace/result.txt: %v", err)
	}
	if string(gotUserFile) != "user output" {
		t.Fatalf("unexpected user output: %q", string(gotUserFile))
	}
	if _, err := os.Stat(filepath.Join(workspaceRoot, "result.txt")); !os.IsNotExist(err) {
		t.Fatalf("expected result.txt NOT in bundle workspace")
	}

	// Verify setupReady gating: without setup step, action is disabled.
	gatedReport, err := RunBundleTest(context.Background(), bundleRoot, BundleTestPlan{
		Inputs: &BundleTestInputs{FieldValues: BundleTestStringMap{"sample": "Ada"}},
		Steps:  []BundleTestStep{{Kind: "action", ActionID: "say-hello"}},
	}, BundleTestOptions{
		WorkspaceDir:      filepath.Join(root, "WS2"),
		UsersWorkspaceDir: filepath.Join(root, "Users2"),
		AppDataDir:        filepath.Join(root, "AppData"),
	})
	if err != nil {
		t.Fatalf("gated RunBundleTest: %v", err)
	}
	if gatedReport.Status != "failed" || gatedReport.Steps[0].Error == nil || !strings.Contains(*gatedReport.Steps[0].Error, "Action is disabled") {
		t.Fatalf("expected disabled action error, got %+v", gatedReport.Steps)
	}

	// Verify plan mismatch message & skip-remaining on failure.
	mismatchReport, err := RunBundleTest(context.Background(), bundleRoot, BundleTestPlan{
		Steps: []BundleTestStep{
			{Kind: "action", PageID: "main", SectionID: "inputs", ActionID: "missing-action"},
			{Kind: "setup"},
		},
	}, BundleTestOptions{
		WorkspaceDir: filepath.Join(root, "WS3"),
		AppDataDir:   filepath.Join(root, "AppData"),
	})
	if err != nil {
		t.Fatalf("mismatch RunBundleTest: %v", err)
	}
	if mismatchReport.Status != "failed" || mismatchReport.Summary.Skipped != 1 {
		t.Fatalf("expected 1 failed + 1 skipped, got %+v", mismatchReport.Summary)
	}
	if mismatchReport.Steps[0].Error == nil || !strings.Contains(*mismatchReport.Steps[0].Error, "dev.wgsextract-gui.go-bundle-test-fixture 1.2.3") {
		t.Fatalf("unexpected mismatch error: %+v", mismatchReport.Steps[0].Error)
	}

	// Verify CLI runner end-to-end writing report and log.
	reportPath := filepath.Join(root, "cli-report.json")
	logPath := filepath.Join(root, "cli.log")
	var outBuf, errBuf bytes.Buffer
	code := RunBundleTestCLI(context.Background(), []string{
		"--run-setup",
		"--action", "say-hello",
		"--input", "sample=Grace",
		"--workspace", filepath.Join(root, "CLIWS"),
		"--users-workspace", filepath.Join(root, "CLIUsers"),
		"--report", reportPath,
		"--log", logPath,
		"--quiet",
		bundleRoot,
	}, &outBuf, &errBuf, nil)
	if code != 0 {
		t.Fatalf("RunBundleTestCLI exited %d: stderr=%s", code, errBuf.String())
	}
	written, err := os.ReadFile(reportPath)
	if err != nil {
		t.Fatalf("read CLI report: %v", err)
	}
	var parsed BundleTestReport
	if err := json.Unmarshal(written, &parsed); err != nil {
		t.Fatalf("unmarshal CLI report: %v", err)
	}
	if parsed.Status != "passed" || parsed.Summary.Passed != 2 {
		t.Fatalf("unexpected CLI report: %+v", parsed)
	}
}

func TestBootstrapTOML(t *testing.T) {
	t.Parallel()
	const raw = "# Preserve comments\nthreads = 2\n"
	if got, err := bootstrapTOML(raw); err != nil || string(got) != raw {
		t.Fatalf("plain TOML changed: %q (%v)", got, err)
	}
	for _, invalid := range []string{`{"path":"config.toml"}`, `{"contents":`, `{"contents":"threads = "}`} {
		if _, err := bootstrapTOML(invalid); err == nil {
			t.Errorf("accepted malformed bootstrap result %q", invalid)
		}
	}
}

func TestRunBundleTest_RealWGSExtractPlanDryRun(t *testing.T) {
	t.Parallel()
	bundleRoot := filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract")
	planPath := filepath.Join("..", "..", "..", "scripts", "installlab", "gui", "wgsextract-plan.json")
	if _, err := os.Stat(bundleRoot); err != nil {
		t.Skipf("WGSExtract bundle not found: %v", err)
	}
	plan, err := LoadBundleTestPlan(planPath)
	if err != nil {
		t.Fatalf("LoadBundleTestPlan: %v", err)
	}
	var actions, sources int
	for _, s := range plan.Steps {
		switch s.Kind {
		case "action":
			actions++
		case "dataSource":
			sources++
		}
	}
	if actions == 0 || sources == 0 {
		t.Fatal("expected both action and dataSource steps in wgsextract-plan.json")
	}
	// Exercise the shipped bootstrap script and resolve the entire plan offline.
	// Install Lab starts with separate app and user workspaces and no config.
	bootstrap := true
	tmp := t.TempDir()
	users := filepath.Join(tmp, "user files")
	report, err := RunBundleTest(context.Background(), bundleRoot, plan, BundleTestOptions{
		WorkspaceDir:      filepath.Join(tmp, "ws"),
		UsersWorkspaceDir: users,
		AppDataDir:        filepath.Join(tmp, "appdata"),
		BootstrapConfig:   &bootstrap,
		DryRun:            true,
	})
	if err != nil {
		t.Fatalf("RunBundleTest dryRun: %v", err)
	}
	config, err := readFlatTOMLStrings(filepath.Join(users, "config.toml"))
	if err != nil {
		t.Fatal(err)
	}
	if got := config["reference_library"]; got != filepath.Join(users, "reference") {
		t.Fatalf("unexpected bootstrapped reference library: %q", got)
	}
	if report.Status != "passed" {
		t.Fatalf("expected all dry-run steps to resolve, got %+v", report.Steps)
	}
	if report.Summary.Skipped != len(plan.Steps) {
		t.Fatalf("expected %d skipped dry-run steps, got %+v", len(plan.Steps), report.Summary)
	}
}

func TestBundleDataSourceSectionAndManifestTimeout(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX source fixture")
	}
	for _, section := range []bool{true, false} {
		t.Run(fmt.Sprint(section), func(t *testing.T) {
			root := t.TempDir()
			if err := os.WriteFile(filepath.Join(root, "source.sh"), []byte("#!/bin/sh\nsleep 0.2\nprintf '{}'\n"), 0700); err != nil {
				t.Fatal(err)
			}
			ds := &DataSourceSpec{Path: "source.sh", TimeoutSeconds: 0.05}
			sec := PageSection{ID: "s"}
			step := BundleTestStep{Kind: "dataSource", PageID: "p", SectionID: "s"}
			if section {
				sec.DataSource = ds
			} else {
				sec.Controls = []ControlSpec{{ID: "c", DataSource: ds}}
				step.ControlID = "c"
			}
			manifest := &BundleManifest{Pages: []BundlePage{{ID: "p", Sections: []PageSection{sec}}}}
			result := runDataSourceTestStep(t.Context(), step, 0, manifest, root, root, root, &bundleTestRuntime{}, NewProcessManager(ProcessManagerOptions{}), false, func(BundleTestEvent) {})
			if !result.TimedOut {
				t.Fatalf("expected manifest timeout, got %+v", result)
			}
		})
	}
}
