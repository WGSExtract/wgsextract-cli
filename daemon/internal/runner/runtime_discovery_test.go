package runner

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"testing"
)

func TestRuntimeDiscoverySkipsUnusableCandidate(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell fixture; native launch is covered by TestRuntimeDiscoveryPythonStarts")
	}
	dir := t.TempDir()
	for name, body := range map[string]string{"python3": "exit 9", "python": "exit 0"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+body+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir)
	got, err := FindRuntime("python3", "python")
	if err != nil || got != filepath.Join(dir, "python") {
		t.Fatalf("got %q, %v", got, err)
	}
}

func TestRuntimeDiscoveryPythonStarts(t *testing.T) {
	python, err := FindRuntime("python3", "python")
	if err != nil {
		t.Fatal(err)
	}
	if err := exec.Command(python, "-I", "-S", "-c", "pass").Run(); err != nil {
		t.Fatal(err)
	}
}

func TestRuntimeDiscoveryMissingDiagnostic(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	_, err := FindRuntime("python3", "python")
	if err == nil || err.Error() != "No working runtime found (python3, python). Install a working runtime or select its executable path; a Store alias may be present but unable to start." {
		t.Fatalf("error = %v", err)
	}
}

func TestRuntimeDiscoveryTimeoutAndCache(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX executable fixture")
	}
	dir := t.TempDir()
	calls := filepath.Join(dir, "calls")
	if err := os.WriteFile(filepath.Join(dir, "python3"), []byte("#!/bin/sh\necho call >> '"+calls+"'\nexec /bin/sleep 10\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "python"), []byte("#!/bin/sh\nexit 0\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	for i := 0; i < 2; i++ {
		got, err := FindRuntime("python3", "python")
		if err != nil || got != filepath.Join(dir, "python") {
			t.Fatalf("got %q, %v", got, err)
		}
	}
	data, err := os.ReadFile(calls)
	if err != nil || string(data) != "call\n" {
		t.Fatalf("calls = %q, %v", data, err)
	}
}

func TestRuntimeDiscoveryAppliesToPreparedWrapper(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX executable fixtures; wrapper preparation is injected")
	}
	dir := t.TempDir()
	for name, body := range map[string]string{"python3": "exit 9", "python": "exit 0"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\n"+body+"\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", dir)
	manager := NewProcessManager(ProcessManagerOptions{
		PrepareWindowsAdmin: func(ResolvedCommand, RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
			return ResolvedCommand{Executable: "python3"}, nil, nil
		},
	})
	result, err := manager.Run(t.Context(), "unused", nil, RunOptions{RequiresAdmin: true})
	if err != nil || result.ExitCode == nil || *result.ExitCode != 0 {
		t.Fatalf("wrapper = %+v, %v", result, err)
	}
}

func TestSetupCommandPreviewDoesNotRequireRuntime(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	cmd, err := SetupCommandForStep(SetupStep{Kind: "setupScript", Value: "example.py"}, dir, "", "")
	if err != nil {
		t.Fatal(err)
	}
	want := "python3"
	if runtime.GOOS == "windows" {
		want = "python"
	}
	if cmd.Executable != want || len(cmd.Arguments) != 1 || cmd.Arguments[0] != filepath.Join(dir, "example.py") {
		t.Fatalf("preview = %+v", cmd)
	}
}
