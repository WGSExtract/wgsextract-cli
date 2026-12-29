package runner

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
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

func TestRuntimeDiscoveryReclaimsExpiredProbes(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX interpreter fixture")
	}
	stale := runtimeProbeKey{path: "expired-probe", environment: "retained environment"}
	runtimeProbes.Store(stale, runtimeProbeResult{true, time.Now().Add(-time.Minute)})
	t.Cleanup(func() { runtimeProbes.Delete(stale) })
	path := filepath.Join(t.TempDir(), "python")
	if err := os.WriteFile(path, []byte("#!/bin/sh\nexit 0\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if ok, _ := runtimeStarts(t.Context(), path, nil); !ok {
		t.Fatal("probe failed")
	}
	if _, ok := runtimeProbes.Load(stale); ok {
		t.Fatal("expired environment retained")
	}
}

func TestRuntimeDiscoveryBoundsAndSupersedesProbes(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX interpreter fixture")
	}
	dir := t.TempDir()
	count := 0
	runtimeProbes.Range(func(k, v any) bool { count++; return true })
	for i := count; i < 128; i++ {
		key := runtimeProbeKey{path: filepath.Join(dir, fmt.Sprintf("cached-%d", i))}
		runtimeProbes.Store(key, runtimeProbeResult{true, time.Now().Add(time.Minute)})
		t.Cleanup(func() { runtimeProbes.Delete(key) })
	}
	path := filepath.Join(dir, "python")
	if err := os.WriteFile(path, []byte("#!/bin/sh\nexit 0\n"), 0700); err != nil {
		t.Fatal(err)
	}
	if ok, _ := runtimeStarts(t.Context(), path, nil); !ok {
		t.Fatal("probe failed")
	}
	count = 0
	var previous runtimeProbeKey
	runtimeProbes.Range(func(k, v any) bool {
		count++
		if k.(runtimeProbeKey).path == path {
			previous = k.(runtimeProbeKey)
		}
		return true
	})
	if count > 128 {
		t.Fatalf("cache grew to %d entries", count)
	}
	if previous.path == "" {
		t.Fatal("missing probe cache entry")
	}
	modified := time.Unix(0, previous.modified).Add(time.Second)
	if err := os.Chtimes(path, modified, modified); err != nil {
		t.Fatal(err)
	}
	if ok, _ := runtimeStarts(t.Context(), path, nil); !ok {
		t.Fatal("updated probe failed")
	}
	if _, ok := runtimeProbes.Load(previous); ok {
		t.Fatal("superseded probe retained")
	}
}
