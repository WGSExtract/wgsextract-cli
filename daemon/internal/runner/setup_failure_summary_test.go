package runner

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestExtractSetupErrorMessage(t *testing.T) {
	pixiStderr := "Error: Pixi >=0.82.0 is required; found pixi 0.69.0 at /usr/local/bin/pixi. Update that Pixi installation (for example with '/usr/local/bin/pixi self-update'), then rerun setup. Your Pixi installation was not changed.\n"
	got := extractSetupErrorMessage(pixiStderr, false)
	if !strings.HasPrefix(got, "Pixi >=0.82.0 is required;") {
		t.Fatalf("unexpected Pixi stderr summary: %q", got)
	}
	if !strings.Contains(got, "self-update") {
		t.Fatalf("missing self-update guidance: %q", got)
	}

	winStderr := "WARNING: transient retry\r\nERROR: Pixi >=0.82.0 is required; found pixi 0.69.0 at C:\\Tools\\pixi\\bin\\pixi.exe. Update that Pixi installation (for example with 'pixi self-update'), then rerun setup. Your Pixi installation was not changed.\r\n"
	gotWin := extractSetupErrorMessage(winStderr, false)
	if !strings.HasPrefix(gotWin, "Pixi >=0.82.0 is required;") || strings.Contains(gotWin, "WARNING:") {
		t.Fatalf("expected last ERROR line only, got %q", gotWin)
	}

	multiline := "Error: Xcode Command Line Tools are required on macOS.\nInstall them with `xcode-select --install`, then rerun this installer.\n"
	gotMulti := extractSetupErrorMessage(multiline, false)
	if !strings.Contains(gotMulti, "Xcode Command Line Tools") || !strings.Contains(gotMulti, "xcode-select --install") {
		t.Fatalf("expected continuation line preserved, got %q", gotMulti)
	}

	if got := extractSetupErrorMessage("normal progress line\n", true); got != "" {
		t.Fatalf("expected non-error stdout ignored when requireErrorPrefix=true, got %q", got)
	}
	if got := extractSetupErrorMessage("Checking...\nERROR: Pixi was not found on PATH.\n", true); got != "Pixi was not found on PATH." {
		t.Fatalf("expected explicit ERROR line from stdout, got %q", got)
	}

	longLine := "Error: " + strings.Repeat("a", maxSetupFailureSummaryRunes+100)
	gotLong := extractSetupErrorMessage(longLine, false)
	if len([]rune(gotLong)) != maxSetupFailureSummaryRunes || !strings.HasSuffix(gotLong, "…") {
		t.Fatalf("expected truncation to %d runes with ellipsis, got len=%d %q", maxSetupFailureSummaryRunes, len([]rune(gotLong)), gotLong)
	}
}

func TestRunSetupPopulatesSummaryErrorFromFailedStep(t *testing.T) {
	root := t.TempDir()
	var scriptRel string
	if runtime.GOOS == "windows" {
		scriptRel = "scripts/fail-pixi.ps1"
		scriptPath := filepath.Join(root, "scripts", "windows", "fail-pixi.ps1")
		if err := os.MkdirAll(filepath.Dir(scriptPath), 0o755); err != nil {
			t.Fatal(err)
		}
		script := "[Console]::Error.WriteLine(\"ERROR: Pixi >=0.82.0 is required; found pixi 0.69.0 at C:\\Tools\\pixi.exe. Update that Pixi installation (for example with 'pixi self-update'), then rerun setup. Your Pixi installation was not changed.\")\nexit 1\n"
		if err := os.WriteFile(scriptPath, []byte(script), 0o600); err != nil {
			t.Fatal(err)
		}
	} else {
		scriptRel = "scripts/fail-pixi.sh"
		scriptPath := filepath.Join(root, "scripts", "posix", "fail-pixi.sh")
		if err := os.MkdirAll(filepath.Dir(scriptPath), 0o755); err != nil {
			t.Fatal(err)
		}
		script := "#!/bin/sh\nprintf \"Error: Pixi >=0.82.0 is required; found pixi 0.69.0 at /usr/local/bin/pixi. Update that Pixi installation (for example with '/usr/local/bin/pixi self-update'), then rerun setup. Your Pixi installation was not changed.\\n\" >&2\nexit 1\n"
		if err := os.WriteFile(scriptPath, []byte(script), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	manifest := &BundleManifest{
		ID:          "wgs-extract",
		DisplayName: "WGS Extract",
		Setup: &SetupSection{
			Steps: []SetupStep{
				{ID: "pixi", Kind: "setupScript", Label: "Check Pixi", Value: scriptRel},
			},
		},
	}
	pm := NewProcessManager(ProcessManagerOptions{})
	var completed *SetupSummary
	summary, err := RunSetup(context.Background(), manifest, root, pm, func(ev SetupEvent) {
		if ev.Type == "complete" && ev.Summary != nil {
			cp := *ev.Summary
			completed = &cp
		}
	}, SetupRunOptions{UsersWorkspace: root, AppDataDir: root})
	if err != nil {
		t.Fatalf("RunSetup returned unexpected transport error: %v", err)
	}
	if summary.Status != "failed" {
		t.Fatalf("expected failed status, got %+v", summary)
	}
	if !strings.Contains(summary.Error, "Pixi >=0.82.0 is required") || !strings.Contains(summary.Error, "self-update") {
		t.Fatalf("expected Pixi update message in summary.Error, got %q", summary.Error)
	}
	if completed == nil || completed.Error != summary.Error {
		t.Fatalf("expected complete event summary.Error=%q, got %+v", summary.Error, completed)
	}
}
