package runner

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"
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
	got, err := FindRuntime(t.Context(), "python3", "python")
	if err != nil || got != filepath.Join(dir, "python") {
		t.Fatalf("got %q, %v", got, err)
	}
}

func TestRuntimeDiscoveryPythonStarts(t *testing.T) {
	python, err := FindRuntime(t.Context(), "python3", "python")
	if err != nil {
		t.Fatal(err)
	}
	if err := exec.Command(python, "-I", "-S", "-c", "pass").Run(); err != nil {
		t.Fatal(err)
	}
}

func TestRuntimeDiscoveryMissingDiagnostic(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	_, err := FindRuntime(t.Context(), "python3", "python")
	if err == nil || err.Error() != "No working runtime found (python3, python). Install a working runtime or select its executable path; a Store alias may be present but unable to start." {
		t.Fatalf("error = %v", err)
	}
}

func TestRuntimeDiscoveryKeepsSlowFirstChoice(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX executable fixture")
	}
	dir := t.TempDir()
	calls := filepath.Join(dir, "calls")
	if err := os.WriteFile(filepath.Join(dir, "python3"), []byte("#!/bin/sh\nif [ -e '"+calls+"' ]; then echo ready >> '"+calls+"'; exit 0; fi\necho call >> '"+calls+"'\nexec /bin/sleep 10\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "python"), []byte("#!/bin/sh\necho success >> '"+calls+"'\nexit 0\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	for i := 0; i < 3; i++ {
		got, err := FindRuntime(t.Context(), "python3", "python")
		if err != nil || got != filepath.Join(dir, "python3") {
			t.Fatalf("got %q, %v", got, err)
		}
	}
	data, err := os.ReadFile(calls)
	if err != nil || string(data) != "call\nready\n" {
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

func TestRuntimeDiscoveryOnlySlowCandidate(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX executable fixture")
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "python3")
	if err := os.WriteFile(path, []byte("#!/bin/sh\nexec /bin/sleep 10\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	got, err := FindRuntime(t.Context(), "python3", "python")
	if err != nil || got != path {
		t.Fatalf("inconclusive probe = %q, %v", got, err)
	}
}

func TestRuntimeDiscoveryCancelsWrapperTree(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX executable fixture")
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "python3")
	childFile := filepath.Join(dir, "child")
	if err := os.WriteFile(path, []byte("#!/bin/sh\n/bin/sleep 10 &\necho $! > '"+childFile+"'\nwait\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	ctx, cancel := context.WithTimeout(t.Context(), 500*time.Millisecond)
	defer cancel()
	_, err := NewProcessManager(ProcessManagerOptions{}).Start(ctx, "python3", nil, RunOptions{})
	if !errors.Is(err, ErrProcessCancelled) {
		t.Errorf("cancelled discovery error = %v", err)
	}
	data, err := os.ReadFile(childFile)
	if err != nil {
		t.Fatal(err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		t.Fatal(err)
	}
	if ProbeDirectChildLiveness(pid) != ChildLivenessExited {
		t.Fatalf("wrapper child %d survived probe cancellation", pid)
	}
}
func TestRuntimeDiscoveryPreservesRequestedName(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("case-sensitive POSIX executable fixture")
	}
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	for _, name := range []string{"powershell", "pwsh", "python3", "python3.exe"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("#!/bin/sh\nexit 0\n"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"powershell", "python3.exe"} {
		got, err := ResolvePlatformCommand(t.Context(), name, nil)
		if err != nil || got.Executable != filepath.Join(dir, name) {
			t.Errorf("requested %q, resolved %q, %v", name, got.Executable, err)
		}
	}
}
