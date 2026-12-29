package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

func TestResolveWindowsAdminSettings(t *testing.T) {
	t.Run("defaults to UAC mode", func(t *testing.T) {
		settings, err := ResolveWindowsAdminSettings([]string{"PATH=C:\\Windows"})
		if err != nil {
			t.Fatalf("ResolveWindowsAdminSettings: %v", err)
		}
		if settings.Mode != "uac" || settings.TaskName != "" || settings.QueueDirectory != "" {
			t.Fatalf("unexpected settings: %+v", settings)
		}
	})

	t.Run("scheduled-task mode requires task name and queue directory", func(t *testing.T) {
		for _, env := range [][]string{
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task"},
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task", "WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=BrokerTask"},
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task", "WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=C:\\Queue"},
		} {
			if _, err := ResolveWindowsAdminSettings(env); err == nil {
				t.Fatalf("expected error for incomplete scheduled-task env %v", env)
			}
		}
	})

	t.Run("scheduled-task mode succeeds with task and queue", func(t *testing.T) {
		settings, err := ResolveWindowsAdminSettings([]string{
			"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task",
			"WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=WGSExtractGUIWindowsAdminBroker",
			`WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=C:\tmp\broker-queue`,
		})
		if err != nil {
			t.Fatalf("ResolveWindowsAdminSettings: %v", err)
		}
		if settings.Mode != "scheduled-task" ||
			settings.TaskName != "WGSExtractGUIWindowsAdminBroker" ||
			settings.QueueDirectory != `C:\tmp\broker-queue` {
			t.Fatalf("unexpected settings: %+v", settings)
		}
	})
}

func TestWindowsCommandLineQuoting(t *testing.T) {
	if got := WindowsCommandLineArgument(""); got != `""` {
		t.Fatalf("WindowsCommandLineArgument(%q) = %q, want %q", "", got, `""`)
	}
	got := WindowsCommandLine([]string{
		"simple",
		"",
		`C:\Program Files\WGSExtract\app`,
		`say "hello"`,
		`trailing\`,
		`spaces and trailing\`,
		"",
	})
	want := `simple "" "C:\Program Files\WGSExtract\app" "say \"hello\"" trailing\ "spaces and trailing\\" ""`
	if got != want {
		t.Fatalf("WindowsCommandLine = %q, want %q", got, want)
	}
}

func TestParseAdminExitCodeStrictValidation(t *testing.T) {
	invalid := []string{"", "   ", "\r\n", "-", "abc", "12abc", "0 1", "+1", "999999999999"}
	for _, raw := range invalid {
		if code, ok := ParseAdminExitCodeText(raw); ok {
			t.Fatalf("ParseAdminExitCodeText(%q) unexpectedly succeeded with %d", raw, code)
		}
	}

	valid := []struct {
		raw  string
		want int
	}{
		{"0", 0},
		{" 0\r\n", 0},
		{"1", 1},
		{"125\n", 125},
		{"-1", -1},
	}
	for _, tc := range valid {
		code, ok := ParseAdminExitCodeText(tc.raw)
		if !ok || code != tc.want {
			t.Fatalf("ParseAdminExitCodeText(%q) = (%d, %v), want (%d, true)", tc.raw, code, ok, tc.want)
		}
	}

	dir := t.TempDir()
	emptyPath := filepath.Join(dir, "empty.txt")
	if err := os.WriteFile(emptyPath, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if code, ok := ParseAdminExitCodeFile(emptyPath); ok {
		t.Fatalf("empty exit-code file must not parse as %d", code)
	}
	nonzeroPath := filepath.Join(dir, "nonzero.txt")
	if err := os.WriteFile(nonzeroPath, []byte("42\r\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if code, ok := ParseAdminExitCodeFile(nonzeroPath); !ok || code != 42 {
		t.Fatalf("ParseAdminExitCodeFile(nonzero) = (%d, %v), want (42, true)", code, ok)
	}
}

func TestWindowsAdminScriptsAndPrepare(t *testing.T) {
	t.Run("launcher script quotes args, sets elevated env, publishes PID/exit atomically, and handles cancel", func(t *testing.T) {
		script := WindowsAdminLauncherScript(
			ResolvedCommand{
				Executable: `C:\Windows\System32\powershell.exe`,
				Args:       []string{"-File", `C:\Work\O'Brien\setup.ps1`, "", "--flag=1"},
			},
			map[string]string{
				"WGSEXTRACT_GUI_APP_DATA": `C:\Work\O'Brien\AppData\WGSExtract-gui`,
				"FOO":                     "bar",
			},
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\tmp\req1.cancel`,
			`C:\tmp\req1.pid`,
		)
		for _, needle := range []string{
			"function Write-AtomicAsciiFile",
			`$tmpPath = "$Path.tmp"`,
			"Move-Item -LiteralPath $tmpPath -Destination $Path -Force",
			"Set-Item -LiteralPath 'Env:\\FOO' -Value 'bar'",
			"Set-Item -LiteralPath 'Env:\\WGSEXTRACT_GUI_APP_DATA' -Value 'C:\\Work\\O''Brien\\AppData\\WGSExtract-gui'",
			"-FilePath 'C:\\Windows\\System32\\powershell.exe'",
			`-ArgumentList '-File C:\Work\O''Brien\setup.ps1 "" --flag=1'`,
			"-RedirectStandardOutput 'C:\\tmp\\stdout.txt'",
			"-RedirectStandardError 'C:\\tmp\\stderr.txt'",
			"$cancelPath = 'C:\\tmp\\req1.cancel'",
			"$pidPath = 'C:\\tmp\\req1.pid'",
			"$childPid -is [int] -and $childPid -ge 2 -and $childPid -le 0x7fffffff",
			"Write-AtomicAsciiFile -Path $pidPath -Value ([string]$childPid)",
			"while (-not $process.WaitForExit(200))",
			"& taskkill.exe /PID $childPid /T /F",
			"Stop-Process -Id $childPid -Force",
			"$process.Kill()",
			"$exited = $process.WaitForExit(5000)",
			"if ($exited -and $process.HasExited)",
			"Elevated command did not exit after cancellation",
			"if ($publishExitCode)",
			"Write-AtomicAsciiFile -Path 'C:\\tmp\\exit-code.txt' -Value ([string]$exitCode)",
		} {
			if !strings.Contains(script, needle) {
				t.Fatalf("launcher script missing %q:\n%s", needle, script)
			}
		}
		if strings.Contains(script, "Set-Content -LiteralPath 'C:\\tmp\\exit-code.txt'") {
			t.Fatalf("launcher script must publish exit code atomically, not with Set-Content:\n%s", script)
		}
	})

	t.Run("wrapper script scheduled-task mode uses strict exit code, stateful UTF-8 decoder, and cancel/pid JSON fields", func(t *testing.T) {
		wrapper, err := WindowsAdminWrapperScript(
			`C:\tmp\launch.ps1`,
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\tmp\req123.cancel`,
			`C:\tmp\req123.pid`,
			`C:\tmp\req123.not-launched`,
			"req123",
			`C:\Program Files\WGSExtract`,
			WindowsAdminSettings{
				Mode:           "scheduled-task",
				TaskName:       "WGSExtractGUIWindowsAdminBroker",
				QueueDirectory: `C:\tmp\admin-queue`,
			},
			1500*time.Millisecond,
		)
		if err != nil {
			t.Fatalf("WindowsAdminWrapperScript: %v", err)
		}
		for _, needle := range []string{
			"$deadline = (Get-Date).AddSeconds(2)",
			"$notLaunchedPath = 'C:\\tmp\\req123.not-launched'",
			"$elevatedLaunchStarted = $false",
			"$elevatedLaunchStarted = $true",
			"Write-AtomicAsciiFile -Path $notLaunchedPath -Value 'not-launched'",
			"$stdoutDecoder = $fileEncoding.GetDecoder()",
			"$stderrDecoder = $fileEncoding.GetDecoder()",
			"$Decoder.GetCharCount($buffer, $offset, $byteCount, $false)",
			"New-Object char[] ([Math]::Max($charCount, 1))",
			"$Decoder.GetChars($buffer, $offset, $byteCount, $chars, 0, $false)",
			"$Decoder.GetCharCount($empty, 0, 0, $true)",
			"function Try-ReadExitCode",
			`$trimmed -notmatch '^-?\d+$'`,
			"[int]::TryParse($trimmed",
			"$requestDirectory = 'C:\\tmp\\admin-queue'",
			"$requestId = 'req123'",
			"($requestId + '.pending.json')",
			"launcherPath = 'C:\\tmp\\launch.ps1'",
			"stderrPath = 'C:\\tmp\\stderr.txt'",
			"exitCodePath = 'C:\\tmp\\exit-code.txt'",
			"cancelPath = 'C:\\tmp\\req123.cancel'",
			"pidPath = 'C:\\tmp\\req123.pid'",
			"workingDirectory = 'C:\\Program Files\\WGSExtract'",
			"& schtasks.exe /Run /TN 'WGSExtractGUIWindowsAdminBroker' | Out-Null",
			"$adminCommandCompleted = Try-ReadExitCode -Path 'C:\\tmp\\exit-code.txt' -Code ([ref]$parsedExitCode)",
			"Write-AtomicAsciiFile -Path $cancelPath -Value 'timeout'",
			"-Flush $true",
		} {
			if !strings.Contains(wrapper, needle) {
				t.Fatalf("scheduled-task wrapper missing %q:\n%s", needle, wrapper)
			}
		}
		if strings.Contains(wrapper, "-Verb RunAs") {
			t.Fatalf("scheduled-task wrapper must not invoke UAC RunAs:\n%s", wrapper)
		}
		if strings.Contains(wrapper, "$fileEncoding.GetString(") {
			t.Fatalf("wrapper must use stateful Decoder instead of stateless GetString:\n%s", wrapper)
		}
	})

	t.Run("wrapper script uac mode uses RunAs", func(t *testing.T) {
		wrapper, err := WindowsAdminWrapperScript(
			`C:\tmp\launch.ps1`,
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\tmp\uac.cancel`,
			`C:\tmp\uac.pid`,
			`C:\tmp\uac.not-launched`,
			"uac1",
			"",
			WindowsAdminSettings{Mode: "uac"},
			0,
		)
		if err != nil {
			t.Fatalf("WindowsAdminWrapperScript: %v", err)
		}
		if !strings.Contains(wrapper, "-Verb RunAs") {
			t.Fatalf("uac wrapper missing -Verb RunAs:\n%s", wrapper)
		}
		if !strings.Contains(wrapper, "$notLaunchedPath = 'C:\\tmp\\uac.not-launched'") {
			t.Fatalf("uac wrapper missing notLaunchedPath:\n%s", wrapper)
		}
		if strings.Contains(wrapper, "schtasks.exe") {
			t.Fatalf("uac wrapper must not reference schtasks.exe:\n%s", wrapper)
		}
	})

	t.Run("PrepareWindowsAdminCommandWithArtifacts stages BOM launcher, cancel/pid paths, and cleans up temp dir", func(t *testing.T) {
		queueDir := filepath.Join(t.TempDir(), "queue")
		cmd, artifacts, err := PrepareWindowsAdminCommandWithArtifacts(
			ResolvedCommand{Executable: "tool.exe", Args: []string{"--check", ""}},
			RunOptions{
				Cwd: t.TempDir(),
				Env: []string{
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task",
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=TestAdminTask",
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=" + queueDir,
				},
				ElevatedEnv: map[string]string{"WGSEXTRACT_GUI_APP_DATA": "C:\\AppData"},
			},
		)
		if err != nil {
			t.Fatalf("PrepareWindowsAdminCommandWithArtifacts: %v", err)
		}
		t.Cleanup(artifacts.Cleanup)
		if cmd.Executable != "powershell.exe" || len(cmd.Args) < 5 || cmd.Args[3] != "-Command" {
			t.Fatalf("unexpected wrapper command: %+v", cmd)
		}
		if artifacts.RequestID == "" ||
			!strings.HasSuffix(artifacts.CancelPath, ".cancel") ||
			!strings.HasSuffix(artifacts.PIDPath, ".pid") ||
			!strings.HasSuffix(artifacts.NotLaunchedPath, ".not-launched") ||
			artifacts.RequestPath != filepath.Join(queueDir, artifacts.RequestID+".pending.json") {
			t.Fatalf("unexpected artifacts: %+v", artifacts)
		}
		raw, err := os.ReadFile(artifacts.LauncherPath)
		if err != nil {
			t.Fatalf("read staged launch.ps1: %v", err)
		}
		if !bytes.HasPrefix(raw, []byte{0xEF, 0xBB, 0xBF}) {
			t.Fatalf("launch.ps1 must begin with UTF-8 BOM for PowerShell 5.1")
		}
		if !strings.Contains(string(raw), "Set-Item -LiteralPath 'Env:\\WGSEXTRACT_GUI_APP_DATA'") {
			t.Fatalf("launch.ps1 missing elevated env: %s", string(raw))
		}
		if !strings.Contains(string(raw), `--check ""`) {
			t.Fatalf("launch.ps1 must preserve empty argument quoting: %s", string(raw))
		}

		if err := artifacts.SignalCancel(); err != nil {
			t.Fatalf("SignalCancel: %v", err)
		}
		if _, err := os.Stat(artifacts.CancelPath); err != nil {
			t.Fatalf("expected cancel file to exist after SignalCancel: %v", err)
		}

		artifacts.Cleanup()
		if _, err := os.Stat(artifacts.TempDir); !os.IsNotExist(err) {
			t.Fatalf("expected tempDir %q to be removed by cleanup, stat err=%v", artifacts.TempDir, err)
		}
	})

	t.Run("broker script publishes exit codes atomically and checks cancelPath before launching", func(t *testing.T) {
		brokerPath := filepath.Join("..", "..", "..", "gui", "scripts", "windows-admin-task-broker.ps1")
		raw, err := os.ReadFile(brokerPath)
		if err != nil {
			t.Fatalf("read broker script: %v", err)
		}
		content := string(raw)
		for _, needle := range []string{
			"function Write-ExitCodeAtomically",
			`$tmpPath = "$ExitCodePath.tmp"`,
			"Move-Item -LiteralPath $tmpPath -Destination $ExitCodePath -Force",
			`$request.PSObject.Properties["cancelPath"]`,
			"Write-ExitCodeAtomically -ExitCodePath $exitCodePath -ExitCode 125",
		} {
			if !strings.Contains(content, needle) {
				t.Fatalf("broker script missing %q:\n%s", needle, content)
			}
		}
		if strings.Contains(content, "Set-Content -LiteralPath $exitCodePath") ||
			strings.Contains(content, "Set-Content -LiteralPath ([string]$request.exitCodePath)") {
			t.Fatalf("broker script must not write exitCodePath non-atomically with Set-Content")
		}
	})
}

func TestWindowsAdminPowerShellHelpersLive(t *testing.T) {
	if _, err := exec.LookPath("pwsh"); err != nil {
		t.Skip("pwsh not available on PATH")
	}
	pwsh, err := FindRuntime(t.Context(), "pwsh")
	if err != nil {
		t.Fatal(err)
	}

	wrapper, err := WindowsAdminWrapperScript(
		"/tmp/launch.ps1",
		"/tmp/stdout.txt",
		"/tmp/stderr.txt",
		"/tmp/exit-code.txt",
		"/tmp/req.cancel",
		"/tmp/req.pid",
		"/tmp/req.not-launched",
		"req1",
		"",
		WindowsAdminSettings{Mode: "uac"},
		0,
	)
	if err != nil {
		t.Fatal(err)
	}
	// Extract the helper function definitions (Write-AtomicAsciiFile, Try-ReadExitCode, Write-NewFileContent)
	// directly from the generated wrapper script so this tests the exact emitted PowerShell code.
	fnStart := strings.Index(wrapper, "function Write-AtomicAsciiFile {")
	fnEnd := strings.Index(wrapper, "\ntry {\n")
	if fnStart < 0 || fnEnd <= fnStart {
		t.Fatalf("could not locate helper functions in generated wrapper script")
	}
	helpers := wrapper[fnStart:fnEnd]

	t.Run("atomic publication and strict exit code parsing", func(t *testing.T) {
		dir := t.TempDir()
		script := strings.Join([]string{
			"$ErrorActionPreference = 'Stop'",
			helpers,
			"$dir = " + PowerShellSingleQuotedString(dir),
			"$emptyPath = Join-Path $dir 'empty.txt'",
			"[IO.File]::WriteAllText($emptyPath, '', [Text.Encoding]::ASCII)",
			"$code = 99",
			"if (Try-ReadExitCode -Path $emptyPath -Code ([ref]$code)) { throw 'empty file parsed as valid exit code' }",
			"$badPath = Join-Path $dir 'bad.txt'",
			"[IO.File]::WriteAllText($badPath, '12abc', [Text.Encoding]::ASCII)",
			"if (Try-ReadExitCode -Path $badPath -Code ([ref]$code)) { throw 'non-integer parsed as valid exit code' }",
			"$okPath = Join-Path $dir 'exit.txt'",
			"Write-AtomicAsciiFile -Path $okPath -Value '125'",
			"if (Test-Path -LiteralPath \"$okPath.tmp\") { throw 'temp file leaked after atomic move' }",
			"if (-not (Try-ReadExitCode -Path $okPath -Code ([ref]$code))) { throw 'valid exit code rejected' }",
			"if ($code -ne 125) { throw \"unexpected code $code\" }",
			"Write-AtomicAsciiFile -Path $okPath -Value '0'",
			"if (-not (Try-ReadExitCode -Path $okPath -Code ([ref]$code)) -or $code -ne 0) { throw \"expected 0, got $code\" }",
		}, "\n")

		out, err := exec.Command(pwsh, "-NoProfile", "-Command", script).CombinedOutput()
		if err != nil {
			t.Fatalf("pwsh exit-code test failed: %v\n%s", err, string(out))
		}
	})

	t.Run("stateful UTF-8 decoder handles split multi-byte sequences without U+FFFD", func(t *testing.T) {
		dir := t.TempDir()
		streamPath := filepath.Join(dir, "stdout.txt")
		script := strings.Join([]string{
			"$ErrorActionPreference = 'Stop'",
			"[Console]::OutputEncoding = [System.Text.Encoding]::ASCII",
			helpers,
			"$fileEncoding = [System.Text.UTF8Encoding]::new($false)",
			"$decoder = $fileEncoding.GetDecoder()",
			"[long]$pos = 0",
			"$path = " + PowerShellSingleQuotedString(streamPath),
			// Write "hi " + first 2 bytes of 4-byte emoji U+1F9EC (F0 9F A7 AC)
			"$chunk1 = [byte[]]@(0x68, 0x69, 0x20, 0xF0, 0x9F)",
			"[IO.File]::WriteAllBytes($path, $chunk1)",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false",
			// Append remaining 2 bytes of emoji + first byte of 3-byte checkmark U+2713 (E2 9C 93)
			"$fs = [IO.File]::Open($path, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)",
			"try { $chunk2 = [byte[]]@(0xA7, 0xAC, 0xE2); $fs.Write($chunk2, 0, $chunk2.Length) } finally { $fs.Dispose() }",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false",
			// Append final 2 bytes of checkmark + newline
			"$fs = [IO.File]::Open($path, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)",
			"try { $chunk3 = [byte[]]@(0x9C, 0x93, 0x0A); $fs.Write($chunk3, 0, $chunk3.Length) } finally { $fs.Dispose() }",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false -Flush $true",
		}, "\n")

		cmd := exec.Command(pwsh, "-NoProfile", "-Command", script)
		var stdout, stderr bytes.Buffer
		cmd.Stdout = &stdout
		cmd.Stderr = &stderr
		if err := cmd.Run(); err != nil {
			t.Fatalf("pwsh utf-8 decoder test failed: %v\nstderr=%s", err, stderr.String())
		}
		want := "hi \U0001F9EC\u2713\n"
		if got := stdout.String(); got != want {
			t.Fatalf("decoded stdout = %q (bytes %x), want %q (bytes %x)", got, []byte(got), want, []byte(want))
		}
		if strings.ContainsRune(stdout.String(), '\uFFFD') {
			t.Fatalf("decoded output contains replacement character U+FFFD: %q", stdout.String())
		}
	})

	t.Run("stateful UTF-8 decoder preserves standalone incomplete multi-byte prefix chunks (GetCharCount == 0)", func(t *testing.T) {
		dir := t.TempDir()
		streamPath := filepath.Join(dir, "stdout-standalone.txt")
		script := strings.Join([]string{
			"$ErrorActionPreference = 'Stop'",
			"[Console]::OutputEncoding = [System.Text.Encoding]::ASCII",
			helpers,
			"$fileEncoding = [System.Text.UTF8Encoding]::new($false)",
			"$decoder = $fileEncoding.GetDecoder()",
			"[long]$pos = 0",
			"$path = " + PowerShellSingleQuotedString(streamPath),
			// Chunk 1: ONLY [0xF0, 0x9F] — zero complete chars (GetCharCount == 0)!
			"$chunk1 = [byte[]]@(0xF0, 0x9F)",
			"[IO.File]::WriteAllBytes($path, $chunk1)",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false",
			// Chunk 2: [0xA7, 0xAC] completing U+1F9EC (🧬)
			"$fs = [IO.File]::Open($path, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)",
			"try { $chunk2 = [byte[]]@(0xA7, 0xAC); $fs.Write($chunk2, 0, $chunk2.Length) } finally { $fs.Dispose() }",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false",
			// Byte-by-byte 4-byte emoji U+1F9EC to verify multi-step 0-char accumulation too
			"foreach ($b in @([byte]0xF0, [byte]0x9F, [byte]0xA7, [byte]0xAC)) {",
			"  $fs = [IO.File]::Open($path, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)",
			"  try { $fs.Write([byte[]]@($b), 0, 1) } finally { $fs.Dispose() }",
			"  Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false",
			"}",
			"Write-NewFileContent -Path $path -Position ([ref]$pos) -Decoder $decoder -IsError $false -Flush $true",
		}, "\n")

		cmd := exec.Command(pwsh, "-NoProfile", "-Command", script)
		var stdout, stderr bytes.Buffer
		cmd.Stdout = &stdout
		cmd.Stderr = &stderr
		if err := cmd.Run(); err != nil {
			t.Fatalf("pwsh standalone multi-byte utf-8 decoder test failed: %v\nstderr=%s", err, stderr.String())
		}
		want := "\U0001F9EC\U0001F9EC"
		if got := stdout.String(); got != want {
			t.Fatalf("decoded stdout = %q (bytes %x), want %q (bytes %x)", got, []byte(got), want, []byte(want))
		}
		if strings.ContainsRune(stdout.String(), '\uFFFD') {
			t.Fatalf("decoded output contains replacement character U+FFFD: %q", stdout.String())
		}
	})

	t.Run("launcher does not publish exit code 125 when cancelled child remains alive", func(t *testing.T) {
		dir := t.TempDir()
		stdoutPath := filepath.Join(dir, "stdout.txt")
		stderrPath := filepath.Join(dir, "stderr.txt")
		exitCodePath := filepath.Join(dir, "exit-code.txt")
		cancelPath := filepath.Join(dir, "req.cancel")
		pidPath := filepath.Join(dir, "req.pid")

		launcher := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: "stub-tool.exe", Args: []string{"--run"}},
			nil,
			stdoutPath,
			stderrPath,
			exitCodePath,
			cancelPath,
			pidPath,
		)
		// Stub Start-Process / taskkill.exe / Stop-Process to simulate a child that refuses to exit.
		harness := strings.Join([]string{
			"function Start-Process {",
			"  [IO.File]::WriteAllText(" + PowerShellSingleQuotedString(cancelPath) + ", 'cancelled', [Text.Encoding]::ASCII)",
			"  $obj = [PSCustomObject]@{ Id = 42424; Handle = [IntPtr]1; HasExited = $false; ExitCode = $null }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return $false }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Kill -Value { }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  return $obj",
			"}",
			"function taskkill.exe { }",
			"function Stop-Process { param([int]$Id, [switch]$Force, $ErrorAction) }",
			launcher,
		}, "\n")

		cmd := exec.Command(pwsh, "-NoProfile", "-Command", harness)
		var stdout, stderr bytes.Buffer
		cmd.Stdout = &stdout
		cmd.Stderr = &stderr
		runErr := cmd.Run()
		if runErr == nil {
			t.Fatalf("expected non-zero exit when cancelled child stays alive; stdout=%q stderr=%q", stdout.String(), stderr.String())
		}
		if _, err := os.Stat(exitCodePath); !os.IsNotExist(err) {
			raw, _ := os.ReadFile(exitCodePath)
			t.Fatalf("expected exitCodePath NOT to be published when child stays alive, got file %q (stat err=%v)", string(raw), err)
		}
		rawStderrFile, _ := os.ReadFile(stderrPath)
		combinedErr := stderr.String() + "\n" + string(rawStderrFile)
		if !strings.Contains(combinedErr, "Elevated command did not exit after cancellation") {
			t.Fatalf("expected stderr to report unconfirmed cancellation exit, got %q", combinedErr)
		}

		// Contrast: when child exit IS confirmed on Kill(), launcher publishes 125 and exits 125.
		dir2 := t.TempDir()
		exitCodePath2 := filepath.Join(dir2, "exit-code.txt")
		cancelPath2 := filepath.Join(dir2, "req.cancel")
		launcher2 := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: "stub-tool.exe", Args: []string{"--run"}},
			nil,
			filepath.Join(dir2, "stdout.txt"),
			filepath.Join(dir2, "stderr.txt"),
			exitCodePath2,
			cancelPath2,
			filepath.Join(dir2, "req.pid"),
		)
		harness2 := strings.Join([]string{
			"function Start-Process {",
			"  [IO.File]::WriteAllText(" + PowerShellSingleQuotedString(cancelPath2) + ", 'cancelled', [Text.Encoding]::ASCII)",
			"  $obj = [PSCustomObject]@{ Id = 42425; Handle = [IntPtr]1; HasExited = $false; ExitCode = $null }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return [bool]$this.HasExited }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Kill -Value { $this.HasExited = $true }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  return $obj",
			"}",
			"function taskkill.exe { }",
			"function Stop-Process { param([int]$Id, [switch]$Force, $ErrorAction) }",
			launcher2,
		}, "\n")
		cmd2 := exec.Command(pwsh, "-NoProfile", "-Command", harness2)
		var exitErr *exec.ExitError
		err2 := cmd2.Run()
		if !errors.As(err2, &exitErr) || exitErr.ExitCode() != 125 {
			t.Fatalf("expected launcher exit code 125 when child exit is confirmed, got err=%v", err2)
		}
		code, ok := ParseAdminExitCodeFile(exitCodePath2)
		if !ok || code != 125 {
			raw, _ := os.ReadFile(exitCodePath2)
			t.Fatalf("expected published exit code 125, got (%d, %v, raw=%q)", code, ok, string(raw))
		}
	})

	t.Run("launcher does not publish exit code when post-spawn PID publication fails while child stays alive", func(t *testing.T) {
		dir := t.TempDir()
		stdoutPath := filepath.Join(dir, "stdout.txt")
		stderrPath := filepath.Join(dir, "stderr.txt")
		exitCodePath := filepath.Join(dir, "exit-code.txt")
		cancelPath := filepath.Join(dir, "req.cancel")
		// Point pidPath inside a non-existent directory so Write-AtomicAsciiFile throws
		// immediately after Start-Process returns a live child while $cancelled is still $false.
		badPIDPath := filepath.Join(dir, "missing-subdir", "req.pid")

		launcher := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: "stub-tool.exe", Args: []string{"--run"}},
			nil,
			stdoutPath,
			stderrPath,
			exitCodePath,
			cancelPath,
			badPIDPath,
		)
		harness := strings.Join([]string{
			"function Start-Process {",
			"  $obj = [PSCustomObject]@{ Id = 42426; Handle = [IntPtr]1; HasExited = $false; ExitCode = $null }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return $false }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Kill -Value { }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  return $obj",
			"}",
			"function taskkill.exe { }",
			"function Stop-Process { param([int]$Id, [switch]$Force, $ErrorAction) }",
			launcher,
		}, "\n")

		cmd := exec.Command(pwsh, "-NoProfile", "-Command", harness)
		var stdout, stderr bytes.Buffer
		cmd.Stdout = &stdout
		cmd.Stderr = &stderr
		var exitErr *exec.ExitError
		runErr := cmd.Run()
		if !errors.As(runErr, &exitErr) || exitErr.ExitCode() != 1 {
			t.Fatalf("expected launcher exit code 1 on post-spawn PID failure with live child, got err=%v stdout=%q stderr=%q", runErr, stdout.String(), stderr.String())
		}
		if _, err := os.Stat(exitCodePath); !os.IsNotExist(err) {
			raw, _ := os.ReadFile(exitCodePath)
			t.Fatalf("expected exitCodePath NOT to be published while child stays alive after PID-publication error, got %q (stat err=%v)", string(raw), err)
		}
		rawStderrFile, _ := os.ReadFile(stderrPath)
		combinedErr := stderr.String() + "\n" + string(rawStderrFile)
		if !strings.Contains(combinedErr, "Elevated command remained alive after launcher failure") {
			t.Fatalf("expected stderr to report live child after launcher failure, got %q", combinedErr)
		}

		// Contrast: when catch-block termination confirms child exit, fallback exit code 1 IS published.
		dir2 := t.TempDir()
		exitCodePath2 := filepath.Join(dir2, "exit-code.txt")
		badPIDPath2 := filepath.Join(dir2, "missing-subdir", "req.pid")
		launcher2 := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: "stub-tool.exe", Args: []string{"--run"}},
			nil,
			filepath.Join(dir2, "stdout.txt"),
			filepath.Join(dir2, "stderr.txt"),
			exitCodePath2,
			filepath.Join(dir2, "req.cancel"),
			badPIDPath2,
		)
		harness2 := strings.Join([]string{
			"function Start-Process {",
			"  $obj = [PSCustomObject]@{ Id = 42427; Handle = [IntPtr]1; HasExited = $false; ExitCode = $null }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return [bool]$this.HasExited }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Kill -Value { $this.HasExited = $true }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  return $obj",
			"}",
			"function taskkill.exe { }",
			"function Stop-Process { param([int]$Id, [switch]$Force, $ErrorAction) }",
			launcher2,
		}, "\n")
		cmd2 := exec.Command(pwsh, "-NoProfile", "-Command", harness2)
		var exitErr2 *exec.ExitError
		err2 := cmd2.Run()
		if !errors.As(err2, &exitErr2) || exitErr2.ExitCode() != 1 {
			t.Fatalf("expected launcher exit code 1 when catch-block kill confirms child exit, got err=%v", err2)
		}
		code, ok := ParseAdminExitCodeFile(exitCodePath2)
		if !ok || code != 1 {
			raw, _ := os.ReadFile(exitCodePath2)
			t.Fatalf("expected published fallback exit code 1 after confirmed child kill, got (%d, %v, raw=%q)", code, ok, string(raw))
		}
	})

	t.Run("generated launcher and wrapper scripts parse cleanly with PowerShell parser", func(t *testing.T) {
		launcher := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: `C:\Tools\setup.exe`, Args: []string{"--label", "", "O'Brien"}},
			map[string]string{"FOO": "bar"},
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\tmp\req.cancel`,
			`C:\tmp\req.pid`,
		)
		schedWrapper, err := WindowsAdminWrapperScript(
			`C:\tmp\launch.ps1`,
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\tmp\req.cancel`,
			`C:\tmp\req.pid`,
			`C:\tmp\req.not-launched`,
			"req1",
			`C:\Program Files\WGSExtract`,
			WindowsAdminSettings{Mode: "scheduled-task", TaskName: "Task", QueueDirectory: `C:\Queue`},
			5*time.Second,
		)
		if err != nil {
			t.Fatal(err)
		}
		dir := t.TempDir()
		files := map[string]string{
			"launch.ps1":        launcher,
			"wrapper-sched.ps1": schedWrapper,
			"wrapper-uac.ps1":   wrapper,
		}
		checks := make([]string, 0, len(files))
		for name, content := range files {
			p := filepath.Join(dir, name)
			if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
				t.Fatal(err)
			}
			check := "$errors = $null; $tokens = $null; [void][System.Management.Automation.Language.Parser]::ParseFile(" +
				PowerShellSingleQuotedString(p) +
				", [ref]$tokens, [ref]$errors); if ($errors.Count -gt 0) { throw (" +
				PowerShellSingleQuotedString(name+": ") + " + ($errors | Out-String)) }"
			checks = append(checks, check)
		}
		if out, err := exec.Command(pwsh, "-NoProfile", "-Command", strings.Join(checks, ";\n")).CombinedOutput(); err != nil {
			t.Fatalf("PowerShell syntax error: %v\n%s", err, string(out))
		}
	})

	t.Run("uac wrapper writes notLaunchedPath only when RunAs fails before launch", func(t *testing.T) {
		// 1. UAC declined -> Start-Process throws before returning a process -> notLaunchedPath written.
		dirDeclined := t.TempDir()
		notLaunchedDeclined := filepath.Join(dirDeclined, "uac.not-launched")
		exitCodeDeclined := filepath.Join(dirDeclined, "exit-code.txt")
		uacDeclinedWrapper, err := WindowsAdminWrapperScript(
			filepath.Join(dirDeclined, "launch.ps1"),
			filepath.Join(dirDeclined, "stdout.txt"),
			filepath.Join(dirDeclined, "stderr.txt"),
			exitCodeDeclined,
			filepath.Join(dirDeclined, "uac.cancel"),
			filepath.Join(dirDeclined, "uac.pid"),
			notLaunchedDeclined,
			"uac-declined",
			"",
			WindowsAdminSettings{Mode: "uac"},
			0,
		)
		if err != nil {
			t.Fatal(err)
		}
		declinedHarness := strings.Join([]string{
			"function Start-Process { throw 'The operation was canceled by the user' }",
			uacDeclinedWrapper,
		}, "\n")
		var exitErr *exec.ExitError
		runErr := exec.Command(pwsh, "-NoProfile", "-Command", declinedHarness).Run()
		if !errors.As(runErr, &exitErr) || exitErr.ExitCode() != 1 {
			t.Fatalf("expected exit 1 on UAC decline, got %v", runErr)
		}
		declinedArtifacts := &WindowsAdminArtifacts{
			Mode:            "uac",
			ExitCodePath:    exitCodeDeclined,
			PIDPath:         filepath.Join(dirDeclined, "uac.pid"),
			NotLaunchedPath: notLaunchedDeclined,
		}
		if !declinedArtifacts.HasNotLaunchedProof() || !declinedArtifacts.ConfirmedCompleteOrNeverLaunched() {
			t.Fatalf("expected UAC decline wrapper to produce affirmative not-launched proof")
		}

		// 2. UAC accepted -> launcher starts and exits 1 WITHOUT writing exitCodePath -> notLaunchedPath MUST NOT be written.
		dirStarted := t.TempDir()
		notLaunchedStarted := filepath.Join(dirStarted, "uac.not-launched")
		exitCodeStarted := filepath.Join(dirStarted, "exit-code.txt")
		uacStartedWrapper, err := WindowsAdminWrapperScript(
			filepath.Join(dirStarted, "launch.ps1"),
			filepath.Join(dirStarted, "stdout.txt"),
			filepath.Join(dirStarted, "stderr.txt"),
			exitCodeStarted,
			filepath.Join(dirStarted, "uac.cancel"),
			filepath.Join(dirStarted, "uac.pid"),
			notLaunchedStarted,
			"uac-started",
			"",
			WindowsAdminSettings{Mode: "uac"},
			0,
		)
		if err != nil {
			t.Fatal(err)
		}
		startedHarness := strings.Join([]string{
			"function Start-Process {",
			"  $obj = [PSCustomObject]@{ HasExited = $true; ExitCode = 1 }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { }",
			"  return $obj",
			"}",
			uacStartedWrapper,
		}, "\n")
		var exitErr2 *exec.ExitError
		runErr2 := exec.Command(pwsh, "-NoProfile", "-Command", startedHarness).Run()
		if !errors.As(runErr2, &exitErr2) || exitErr2.ExitCode() != 1 {
			t.Fatalf("expected exit 1 on post-launch unconfirmed launcher failure, got %v", runErr2)
		}
		startedArtifacts := &WindowsAdminArtifacts{
			Mode:            "uac",
			ExitCodePath:    exitCodeStarted,
			PIDPath:         filepath.Join(dirStarted, "uac.pid"),
			NotLaunchedPath: notLaunchedStarted,
		}
		if startedArtifacts.HasNotLaunchedProof() || startedArtifacts.ConfirmedCompleteOrNeverLaunched() {
			t.Fatalf("expected post-launch failure without exitCodePath NOT to claim non-launch or completion")
		}
	})

	t.Run("broker skips pre-cancelled queued request and atomically publishes exit code 125", func(t *testing.T) {
		brokerPath, err := filepath.Abs(filepath.Join("..", "..", "..", "gui", "scripts", "windows-admin-task-broker.ps1"))
		if err != nil {
			t.Fatal(err)
		}
		dir := t.TempDir()
		queueDir := filepath.Join(dir, "queue")
		if err := os.MkdirAll(queueDir, 0o755); err != nil {
			t.Fatal(err)
		}
		cancelPath := filepath.Join(dir, "req1.cancel")
		exitCodePath := filepath.Join(dir, "exit-code.txt")
		stderrPath := filepath.Join(dir, "stderr.txt")
		if err := os.WriteFile(cancelPath, []byte("cancelled\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		reqObj := map[string]string{
			"launcherPath": filepath.Join(dir, "must-not-run.ps1"),
			"stderrPath":   stderrPath,
			"exitCodePath": exitCodePath,
			"cancelPath":   cancelPath,
			"pidPath":      filepath.Join(dir, "req1.pid"),
		}
		rawReq, _ := json.Marshal(reqObj)
		if err := os.WriteFile(filepath.Join(queueDir, "req1.pending.json"), rawReq, 0o600); err != nil {
			t.Fatal(err)
		}

		out, err := exec.Command(pwsh, "-NoProfile", "-File", brokerPath, "-QueueDirectory", queueDir).CombinedOutput()
		if err != nil {
			t.Fatalf("broker failed on cancelled request: %v\n%s", err, string(out))
		}
		code, ok := ParseAdminExitCodeFile(exitCodePath)
		if !ok || code != 125 {
			raw, _ := os.ReadFile(exitCodePath)
			t.Fatalf("expected exitCodePath=125, got (%d, %v, raw=%q)", code, ok, string(raw))
		}
		if _, err := os.Stat(exitCodePath + ".tmp"); !os.IsNotExist(err) {
			t.Fatalf("expected no leaked .tmp file after broker atomic write")
		}
	})

	t.Run("broker does not synthesize exitCodePath after cancellation-aware launcher omits it on unkillable child", func(t *testing.T) {
		brokerPath, err := filepath.Abs(filepath.Join("..", "..", "..", "gui", "scripts", "windows-admin-task-broker.ps1"))
		if err != nil {
			t.Fatal(err)
		}

		// Provide a fake SystemRoot with System32/WindowsPowerShell/v1.0/powershell.exe -> pwsh
		// on non-Windows so the real broker script executes the launcher end-to-end.
		brokerEnv := append([]string(nil), os.Environ()...)
		if runtime.GOOS != "windows" {
			fakeSysRoot := t.TempDir()
			psDir := filepath.Join(fakeSysRoot, "System32", "WindowsPowerShell", "v1.0")
			if err := os.MkdirAll(psDir, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(pwsh, filepath.Join(psDir, "powershell.exe")); err != nil {
				t.Fatal(err)
			}
			brokerEnv = append(brokerEnv, "SystemRoot="+fakeSysRoot)
		}

		runBroker := func(queueDir string) ([]byte, error) {
			c := exec.Command(pwsh, "-NoProfile", "-File", brokerPath, "-QueueDirectory", queueDir)
			c.Env = brokerEnv
			return c.CombinedOutput()
		}

		// 1. Cancellation-aware request: launcher runs, observes cancel on an unkillable child,
		// exits non-zero WITHOUT writing exitCodePath -> broker MUST NOT synthesize exitCodePath.
		dir := t.TempDir()
		queueDir := filepath.Join(dir, "queue")
		if err := os.MkdirAll(queueDir, 0o755); err != nil {
			t.Fatal(err)
		}
		stdoutPath := filepath.Join(dir, "stdout.txt")
		stderrPath := filepath.Join(dir, "stderr.txt")
		exitCodePath := filepath.Join(dir, "exit-code.txt")
		cancelPath := filepath.Join(dir, "req-unkillable.cancel")
		pidPath := filepath.Join(dir, "req-unkillable.pid")
		launcherPath := filepath.Join(dir, "launch.ps1")

		launcherBody := WindowsAdminLauncherScript(
			ResolvedCommand{Executable: "stub-tool.exe", Args: []string{"--run"}},
			nil,
			stdoutPath,
			stderrPath,
			exitCodePath,
			cancelPath,
			pidPath,
		)
		launcherScript := strings.Join([]string{
			"function Start-Process {",
			"  [IO.File]::WriteAllText(" + PowerShellSingleQuotedString(cancelPath) + ", 'cancelled', [Text.Encoding]::ASCII)",
			"  $obj = [PSCustomObject]@{ Id = 42428; Handle = [IntPtr]1; HasExited = $false; ExitCode = $null }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($ms) return $false }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Kill -Value { }",
			"  $obj | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }",
			"  return $obj",
			"}",
			"function taskkill.exe { }",
			"function Stop-Process { param([int]$Id, [switch]$Force, $ErrorAction) }",
			launcherBody,
		}, "\n")
		if err := os.WriteFile(launcherPath, []byte(launcherScript), 0o600); err != nil {
			t.Fatal(err)
		}
		reqObj := map[string]string{
			"launcherPath": launcherPath,
			"stderrPath":   stderrPath,
			"exitCodePath": exitCodePath,
			"cancelPath":   cancelPath,
			"pidPath":      pidPath,
		}
		rawReq, _ := json.Marshal(reqObj)
		if err := os.WriteFile(filepath.Join(queueDir, "req-unkillable.pending.json"), rawReq, 0o600); err != nil {
			t.Fatal(err)
		}

		out, err := runBroker(queueDir)
		if err != nil {
			t.Fatalf("broker invocation failed: %v\n%s", err, string(out))
		}
		if _, err := os.Stat(exitCodePath); !os.IsNotExist(err) {
			raw, _ := os.ReadFile(exitCodePath)
			t.Fatalf("broker MUST NOT synthesize exitCodePath after cancellation-aware launcher left it absent, got %q (stat err=%v)", string(raw), err)
		}
		rawStderr, _ := os.ReadFile(stderrPath)
		if !strings.Contains(string(rawStderr), "Elevated command did not exit after cancellation") {
			t.Fatalf("expected launcher stderr proving launcher ran, got stderrPath=%q brokerOut=%q", string(rawStderr), string(out))
		}

		// 2. Genuine pre-launch failure (missing launcherPath) on a cancellation-aware request
		// MUST still synthesize fallback exit code 1.
		missingExitCodePath := filepath.Join(dir, "missing-exit-code.txt")
		missingStderrPath := filepath.Join(dir, "missing-stderr.txt")
		missingReq := map[string]string{
			"launcherPath": filepath.Join(dir, "does-not-exist.ps1"),
			"stderrPath":   missingStderrPath,
			"exitCodePath": missingExitCodePath,
			"cancelPath":   filepath.Join(dir, "missing.cancel"),
			"pidPath":      filepath.Join(dir, "missing.pid"),
		}
		rawMissing, _ := json.Marshal(missingReq)
		if err := os.WriteFile(filepath.Join(queueDir, "req-missing.pending.json"), rawMissing, 0o600); err != nil {
			t.Fatal(err)
		}
		out, err = runBroker(queueDir)
		if err != nil {
			t.Fatalf("broker invocation failed on missing launcher: %v\n%s", err, string(out))
		}
		code, ok := ParseAdminExitCodeFile(missingExitCodePath)
		if !ok || code != 1 {
			raw, _ := os.ReadFile(missingExitCodePath)
			t.Fatalf("expected pre-launch missing launcher to synthesize exit code 1, got (%d, %v, raw=%q)", code, ok, string(raw))
		}

		// 3. Legacy request without cancelPath or pidPath still synthesizes launcher exit code.
		legacyLauncherPath := filepath.Join(dir, "legacy.ps1")
		if err := os.WriteFile(legacyLauncherPath, []byte("exit 7\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		legacyExitCodePath := filepath.Join(dir, "legacy-exit-code.txt")
		legacyReq := map[string]string{
			"launcherPath": legacyLauncherPath,
			"stderrPath":   filepath.Join(dir, "legacy-stderr.txt"),
			"exitCodePath": legacyExitCodePath,
		}
		rawLegacy, _ := json.Marshal(legacyReq)
		if err := os.WriteFile(filepath.Join(queueDir, "req-legacy.pending.json"), rawLegacy, 0o600); err != nil {
			t.Fatal(err)
		}
		out, err = runBroker(queueDir)
		if err != nil {
			t.Fatalf("broker invocation failed on legacy request: %v\n%s", err, string(out))
		}
		code, ok = ParseAdminExitCodeFile(legacyExitCodePath)
		if !ok || code != 7 {
			raw, _ := os.ReadFile(legacyExitCodePath)
			t.Fatalf("expected legacy request to synthesize exit code 7, got (%d, %v, raw=%q)", code, ok, string(raw))
		}
	})
}

func TestElevatedShutdownReservesWrapperStopTime(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		pm := NewProcessManager(ProcessManagerOptions{})
		ctx, cancel := context.WithTimeout(t.Context(), 4*time.Second)
		defer cancel()
		if err := pm.Shutdown(ctx); err != nil {
			t.Fatal(err)
		}
		start := time.Now()
		if pm.waitForElevatedCancel(&WindowsAdminArtifacts{}, nil, defaultElevatedCancelGrace) {
			t.Fatal("missing acknowledgement reported as confirmed")
		}
		if elapsed := time.Since(start); elapsed != 2*time.Second {
			t.Fatalf("waited %s for acknowledgement, want 2s", elapsed)
		}
	})
}

func TestProcessManagerElevatedCancellationOrdering(t *testing.T) {
	sleepCmd := func() ResolvedCommand {
		if runtime.GOOS == "windows" {
			return ResolvedCommand{Executable: "cmd.exe", Args: []string{"/c", "ping -n 30 127.0.0.1 >nul"}}
		}
		return ResolvedCommand{Executable: "/bin/sh", Args: []string{"-c", "sleep 30"}}
	}

	t.Run("shutdown leaves unconfirmed elevation evidence and rejects later starts", func(t *testing.T) {
		dir := t.TempDir()
		cancelPath := filepath.Join(dir, "pending.cancel")
		pm := NewProcessManager(ProcessManagerOptions{PrepareWindowsAdmin: func(ResolvedCommand, RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
			return sleepCmd(), &WindowsAdminArtifacts{RequestID: "pending", CancelPath: cancelPath, ExitCodePath: filepath.Join(dir, "exit-code.txt"), Cleanup: func() { _ = os.RemoveAll(dir) }}, nil
		}})
		handle, err := pm.Start(t.Context(), "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
		defer cancel()
		err = pm.Shutdown(ctx)
		if err == nil || err.Error() != fmt.Sprintf("Elevated process %d did not confirm cancellation. Retained request pending.", handle.PID()) {
			t.Errorf("shutdown result = %v", err)
		}
		if handle.TerminationState() != "failed" || pm.ActiveCount() != 1 {
			t.Errorf("state = %s, active = %d", handle.TerminationState(), pm.ActiveCount())
		}
		if data, err := os.ReadFile(cancelPath); err != nil || string(data) != "cancelled\n" {
			t.Fatalf("cancel record = %q, %v", data, err)
		}
		if _, err := pm.Start(t.Context(), "ignored-tool", nil, RunOptions{}); !errors.Is(err, ErrProcessManagerClosed) {
			t.Errorf("late start = %v", err)
		}
	})

	t.Run("signals cancelPath FIRST and waits for elevated exit-code confirmation before terminating wrapper and cleanup", func(t *testing.T) {
		var (
			mu         sync.Mutex
			events     []string
			cleanupRan bool
			termCalled bool
		)
		record := func(ev string) {
			mu.Lock()
			events = append(events, ev)
			mu.Unlock()
		}

		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "req-cancel.cancel")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")

		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			TerminateTree: func(ctx context.Context, pid int, grace time.Duration) error {
				mu.Lock()
				termCalled = true
				cleanedBeforeTerm := cleanupRan
				mu.Unlock()
				record("terminate-tree")
				if cleanedBeforeTerm {
					t.Errorf("cleanup ran before TerminateTree")
				}
				return TerminateProcessTree(ctx, pid, grace)
			},
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return sleepCmd(), &WindowsAdminArtifacts{
					Mode:         windowsAdminScheduledTaskMode,
					RequestID:    "req-cancel",
					TempDir:      tempDir,
					ExitCodePath: exitCodePath,
					CancelPath:   cancelPath,
					CancelGrace:  2 * time.Second,
					Cleanup: func() {
						mu.Lock()
						cleanupRan = true
						mu.Unlock()
						record("cleanup")
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		// Simulate elevated broker/launcher observing cancelPath and publishing exit code atomically.
		brokerDone := make(chan struct{})
		go func() {
			defer close(brokerDone)
			deadline := time.Now().Add(3 * time.Second)
			for time.Now().Before(deadline) {
				if _, err := os.Stat(cancelPath); err == nil {
					mu.Lock()
					if termCalled {
						t.Errorf("TerminateTree ran BEFORE elevated launcher observed cancelPath")
					}
					if cleanupRan {
						t.Errorf("cleanup ran BEFORE elevated launcher observed cancelPath")
					}
					mu.Unlock()
					record("cancel-observed")
					time.Sleep(100 * time.Millisecond)
					tmp := exitCodePath + ".tmp"
					_ = os.WriteFile(tmp, []byte("125\n"), 0o600)
					_ = os.Rename(tmp, exitCodePath)
					record("exit-code-published")
					return
				}
				time.Sleep(10 * time.Millisecond)
			}
		}()

		handle, err := pm.Start(ctx, "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		cancel()

		_, waitErr := handle.Wait()
		if !errors.Is(waitErr, ErrProcessCancelled) {
			t.Fatalf("expected ErrProcessCancelled, got %v", waitErr)
		}
		<-handle.Exited()
		<-brokerDone

		mu.Lock()
		gotEvents := append([]string(nil), events...)
		mu.Unlock()

		idxOf := func(name string) int {
			for i, ev := range gotEvents {
				if ev == name {
					return i
				}
			}
			return -1
		}
		iCancel := idxOf("cancel-observed")
		iExit := idxOf("exit-code-published")
		iTerm := idxOf("terminate-tree")
		iClean := idxOf("cleanup")
		if iCancel < 0 || iExit < 0 || iTerm < 0 || iClean < 0 {
			t.Fatalf("missing lifecycle events, got %v", gotEvents)
		}
		if !(iCancel < iExit && iExit < iTerm && iTerm < iClean) {
			t.Fatalf("expected order cancel-observed < exit-code-published < terminate-tree < cleanup, got %v", gotEvents)
		}
		if _, err := os.Stat(tempDir); !os.IsNotExist(err) {
			t.Fatalf("expected tempDir removed after confirmation, stat err=%v", err)
		}
	})

	t.Run("timeout without elevated exit-code acknowledgement fails termination and preserves artifacts", func(t *testing.T) {
		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "req-timeout.cancel")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")
		grace := 180 * time.Millisecond

		var (
			mu            sync.Mutex
			cancelAt      time.Time
			terminateAt   time.Time
			cleanupCalled bool
			cancelExisted bool
		)

		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			TerminateTree: func(ctx context.Context, pid int, g time.Duration) error {
				mu.Lock()
				terminateAt = time.Now()
				_, statErr := os.Stat(cancelPath)
				cancelExisted = statErr == nil
				mu.Unlock()
				return TerminateProcessTree(ctx, pid, g)
			},
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return sleepCmd(), &WindowsAdminArtifacts{
					Mode:         windowsAdminScheduledTaskMode,
					RequestID:    "req-timeout",
					TempDir:      tempDir,
					ExitCodePath: exitCodePath,
					CancelPath:   cancelPath,
					CancelGrace:  grace,
					Cleanup: func() {
						mu.Lock()
						cleanupCalled = true
						mu.Unlock()
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		go func() {
			deadline := time.Now().Add(2 * time.Second)
			for time.Now().Before(deadline) {
				if _, err := os.Stat(cancelPath); err == nil {
					mu.Lock()
					cancelAt = time.Now()
					mu.Unlock()
					return
				}
				time.Sleep(10 * time.Millisecond)
			}
		}()

		handle, startErr := pm.Start(context.Background(), "ignored-tool", nil, RunOptions{
			RequiresAdmin: true,
			Timeout:       80 * time.Millisecond,
		})
		if startErr != nil {
			t.Fatalf("Start: %v", startErr)
		}
		_, err := handle.Wait()
		if !errors.Is(err, ErrProcessTimedOut) {
			t.Fatalf("expected ErrProcessTimedOut, got %v", err)
		}

		// Give pipe-close goroutines time to run and verify watchFailedTreeExit does NOT falsely confirm.
		time.Sleep(120 * time.Millisecond)

		mu.Lock()
		gotCancelExisted := cancelExisted
		gotCancelAt := cancelAt
		gotTerminateAt := terminateAt
		gotCleanupCalled := cleanupCalled
		mu.Unlock()

		if !gotCancelExisted || gotCancelAt.IsZero() {
			t.Fatalf("expected cancelPath to be created before TerminateTree")
		}
		if elapsed := gotTerminateAt.Sub(gotCancelAt); elapsed < grace-40*time.Millisecond {
			t.Fatalf("TerminateTree ran too early after cancelPath (%v < grace %v)", elapsed, grace)
		}
		if got := handle.TerminationState(); got != "failed" {
			t.Fatalf("expected TerminationState() == %q without elevated exit code, got %q", "failed", got)
		}
		if gotCleanupCalled {
			t.Fatalf("expected cleanup NOT to be called when elevated cancellation is unconfirmed")
		}
		if _, err := os.Stat(cancelPath); err != nil {
			t.Fatalf("expected cancelPath to remain preserved on disk, stat err=%v", err)
		}
		select {
		case <-handle.Exited():
			t.Fatalf("expected handle.Exited() to stay open while elevated termination is unconfirmed")
		default:
		}
		if pm.ActiveCount() != 1 {
			t.Fatalf("expected unconfirmed elevated process to remain tracked (ActiveCount=1), got %d", pm.ActiveCount())
		}
	})

	t.Run("early wrapper exit without elevated exit-code acknowledgement waits full grace, fails termination, and preserves artifacts", func(t *testing.T) {
		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "req-early-exit.cancel")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")
		grace := 200 * time.Millisecond

		// Wrapper exits immediately upon seeing cancelPath WITHOUT publishing exitCodePath.
		earlyExitWrapper := func() ResolvedCommand {
			if runtime.GOOS == "windows" {
				return ResolvedCommand{
					Executable: "powershell.exe",
					Args:       []string{"-NoProfile", "-Command", "while (-not (Test-Path -LiteralPath " + PowerShellSingleQuotedString(cancelPath) + ")) { Start-Sleep -Milliseconds 10 }; exit 1"},
				}
			}
			return ResolvedCommand{
				Executable: "/bin/sh",
				Args:       []string{"-c", "while [ ! -f \"$1\" ]; do sleep 0.01; done; exit 1", "sh", cancelPath},
			}
		}

		var (
			mu            sync.Mutex
			cleanupCalled bool
		)
		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return earlyExitWrapper(), &WindowsAdminArtifacts{
					Mode:         windowsAdminScheduledTaskMode,
					RequestID:    "req-early-exit",
					TempDir:      tempDir,
					ExitCodePath: exitCodePath,
					CancelPath:   cancelPath,
					CancelGrace:  grace,
					Cleanup: func() {
						mu.Lock()
						cleanupCalled = true
						mu.Unlock()
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		handle, err := pm.Start(ctx, "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatalf("Start: %v", err)
		}

		cancelStart := time.Now()
		cancel()
		_, waitErr := handle.Wait()
		elapsed := time.Since(cancelStart)
		if !errors.Is(waitErr, ErrProcessCancelled) {
			t.Fatalf("expected ErrProcessCancelled, got %v", waitErr)
		}
		if elapsed < grace-40*time.Millisecond {
			t.Fatalf("early wrapper exit bypassed elevated cancel grace (%v < %v)", elapsed, grace)
		}

		time.Sleep(120 * time.Millisecond)

		if got := handle.TerminationState(); got != "failed" {
			t.Fatalf("expected TerminationState() == %q after early wrapper exit without exitCodePath, got %q", "failed", got)
		}
		mu.Lock()
		gotCleanup := cleanupCalled
		mu.Unlock()
		if gotCleanup {
			t.Fatalf("expected cleanup NOT to run when wrapper exited early without elevated exit code")
		}
		if _, err := os.Stat(cancelPath); err != nil {
			t.Fatalf("expected cancelPath preserved on disk, stat err=%v", err)
		}
		if _, err := os.Stat(tempDir); err != nil {
			t.Fatalf("expected tempDir preserved on disk, stat err=%v", err)
		}
		select {
		case <-handle.Exited():
			t.Fatalf("expected handle.Exited() NOT closed after early wrapper exit without elevated exit code")
		default:
		}
		if pm.ActiveCount() != 1 {
			t.Fatalf("expected ActiveCount == 1, got %d", pm.ActiveCount())
		}

		// Once the elevated broker finally publishes a valid exit code, a retry confirms and cleans up.
		tmp := exitCodePath + ".tmp"
		if err := os.WriteFile(tmp, []byte("125\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, exitCodePath); err != nil {
			t.Fatal(err)
		}
		if err := handle.Terminate(context.Background()); err != nil {
			t.Fatalf("retry Terminate after elevated exit code published failed: %v", err)
		}
		<-handle.Exited()
		if got := handle.TerminationState(); got != "confirmed" {
			t.Fatalf("expected TerminationState() == %q after broker confirmation retry, got %q", "confirmed", got)
		}
		mu.Lock()
		gotCleanup = cleanupCalled
		mu.Unlock()
		if !gotCleanup {
			t.Fatalf("expected cleanup to run once elevated completion was confirmed on retry")
		}
	})

	t.Run("grace expiry without elevated acknowledgement kills wrapper, keeps terminationState failed, and preserves artifacts", func(t *testing.T) {
		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "req-grace-expiry.cancel")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")
		grace := 160 * time.Millisecond

		var (
			mu            sync.Mutex
			termCalled    bool
			cleanupCalled bool
		)
		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			TerminateTree: func(ctx context.Context, pid int, g time.Duration) error {
				mu.Lock()
				termCalled = true
				mu.Unlock()
				return TerminateProcessTree(ctx, pid, g)
			},
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return sleepCmd(), &WindowsAdminArtifacts{
					Mode:         windowsAdminScheduledTaskMode,
					RequestID:    "req-grace-expiry",
					TempDir:      tempDir,
					ExitCodePath: exitCodePath,
					CancelPath:   cancelPath,
					CancelGrace:  grace,
					Cleanup: func() {
						mu.Lock()
						cleanupCalled = true
						mu.Unlock()
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		handle, err := pm.Start(ctx, "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatalf("Start: %v", err)
		}

		// Direct Terminate call must also return an error when grace expires without elevated exit code.
		termErr := handle.Terminate(context.Background())
		if termErr == nil {
			t.Fatalf("expected Terminate to return error when elevated cancellation is unconfirmed")
		}

		time.Sleep(120 * time.Millisecond)

		mu.Lock()
		gotTerm := termCalled
		gotCleanup := cleanupCalled
		mu.Unlock()

		if !gotTerm {
			t.Fatalf("expected wrapper process tree to be terminated on grace expiry")
		}
		if got := handle.TerminationState(); got != "failed" {
			t.Fatalf("expected TerminationState() == %q after grace expiry, got %q", "failed", got)
		}
		if gotCleanup {
			t.Fatalf("expected cleanup NOT to be called when grace expires without elevated exit code")
		}
		if _, err := os.Stat(cancelPath); err != nil {
			t.Fatalf("expected cancelPath preserved on disk, stat err=%v", err)
		}
		if _, err := os.Stat(tempDir); err != nil {
			t.Fatalf("expected tempDir preserved on disk, stat err=%v", err)
		}
		select {
		case <-handle.Exited():
			t.Fatalf("expected handle.Exited() NOT closed after unconfirmed grace expiry")
		default:
		}
		if pm.ActiveCount() != 1 {
			t.Fatalf("expected ActiveCount == 1, got %d", pm.ActiveCount())
		}
	})

	t.Run("uncancelled UAC wrapper exit without elevated exit code or non-launch proof preserves tracking and artifacts", func(t *testing.T) {
		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "uac-uncancelled.cancel")
		pidPath := filepath.Join(tempDir, "uac-uncancelled.pid")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")
		notLaunchedPath := filepath.Join(tempDir, "uac-uncancelled.not-launched")

		// Pre-create cancel/pid artifacts simulating an elevated launcher that spawned its child,
		// then failed before publishing exitCodePath while the wrapper exited 1 with an uncancelled context.
		if err := os.WriteFile(pidPath, []byte("42429\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		exitNonZeroWrapper := func() ResolvedCommand {
			if runtime.GOOS == "windows" {
				return ResolvedCommand{
					Executable: "powershell.exe",
					Args:       []string{"-NoProfile", "-Command", "[Console]::Error.WriteLine('Elevated command remained alive after launcher failure'); exit 1"},
				}
			}
			return ResolvedCommand{
				Executable: "/bin/sh",
				Args:       []string{"-c", "echo 'Elevated command remained alive after launcher failure' >&2; exit 1"},
			}
		}

		var (
			mu            sync.Mutex
			cleanupCalled bool
		)
		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return exitNonZeroWrapper(), &WindowsAdminArtifacts{
					Mode:            "uac",
					RequestID:       "uac-uncancelled",
					TempDir:         tempDir,
					ExitCodePath:    exitCodePath,
					CancelPath:      cancelPath,
					PIDPath:         pidPath,
					NotLaunchedPath: notLaunchedPath,
					CancelGrace:     120 * time.Millisecond,
					Cleanup: func() {
						mu.Lock()
						cleanupCalled = true
						mu.Unlock()
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		// Context is NEVER cancelled.
		handle, err := pm.Start(context.Background(), "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatalf("Start: %v", err)
		}

		res, waitErr := handle.Wait()
		if waitErr != nil {
			t.Fatalf("expected Wait to return ProcessResult (not error), got %v", waitErr)
		}
		if res.ExitCode == nil || *res.ExitCode != 1 {
			t.Fatalf("expected wrapper exit code 1, got %+v", res.ExitCode)
		}

		// Wait() has returned after the direct child exited and was reaped.
		mu.Lock()
		gotCleanup := cleanupCalled
		mu.Unlock()
		if gotCleanup {
			t.Fatalf("expected cleanup NOT to run when wrapper exited with uncancelled context and no elevated completion or non-launch proof")
		}
		if _, err := os.Stat(pidPath); err != nil {
			t.Fatalf("expected pidPath preserved on disk, stat err=%v", err)
		}
		if _, err := os.Stat(tempDir); err != nil {
			t.Fatalf("expected tempDir preserved on disk, stat err=%v", err)
		}
		select {
		case <-handle.Exited():
			t.Fatalf("expected handle.Exited() to stay open while elevated child completion is unconfirmed")
		default:
		}
		if pm.ActiveCount() != 1 {
			t.Fatalf("expected ActiveCount == 1 while elevated child completion is unconfirmed, got %d", pm.ActiveCount())
		}

		// Calling Terminate while exitCodePath is still absent must signal cancelPath, fail, and keep tracking/artifacts.
		if err := handle.Terminate(context.Background()); err == nil {
			t.Fatalf("expected Terminate to fail while elevated child still has not published exitCodePath")
		}
		if _, err := os.Stat(cancelPath); err != nil {
			t.Fatalf("expected cancelPath created and preserved on disk, stat err=%v", err)
		}
		if _, err := os.Stat(pidPath); err != nil {
			t.Fatalf("expected pidPath still preserved on disk after failed Terminate, stat err=%v", err)
		}
		if pm.ActiveCount() != 1 {
			t.Fatalf("expected ActiveCount == 1 after failed Terminate, got %d", pm.ActiveCount())
		}

		// Once elevated completion IS affirmatively published, retry Terminate confirms and cleans up.
		tmp := exitCodePath + ".tmp"
		if err := os.WriteFile(tmp, []byte("125\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, exitCodePath); err != nil {
			t.Fatal(err)
		}
		if err := handle.Terminate(context.Background()); err != nil {
			t.Fatalf("expected retry Terminate after elevated exitCodePath published to succeed, got %v", err)
		}
		select {
		case <-handle.Exited():
		case <-time.After(2 * time.Second):
			t.Fatalf("timed out waiting for handle.Exited() after elevated exit code confirmation")
		}
		mu.Lock()
		gotCleanup = cleanupCalled
		mu.Unlock()
		if !gotCleanup {
			t.Fatalf("expected cleanup to run once elevated completion was confirmed")
		}
		if pm.ActiveCount() != 0 {
			t.Fatalf("expected ActiveCount == 0 after confirmed completion, got %d", pm.ActiveCount())
		}
	})

	t.Run("uncancelled UAC wrapper exit with affirmative non-launch proof cleans up and removes active tracking", func(t *testing.T) {
		tempDir := t.TempDir()
		cancelPath := filepath.Join(tempDir, "uac-declined.cancel")
		pidPath := filepath.Join(tempDir, "uac-declined.pid")
		exitCodePath := filepath.Join(tempDir, "exit-code.txt")
		notLaunchedPath := filepath.Join(tempDir, "uac-declined.not-launched")

		declinedWrapper := func() ResolvedCommand {
			if runtime.GOOS == "windows" {
				return ResolvedCommand{
					Executable: "powershell.exe",
					Args:       []string{"-NoProfile", "-Command", "[IO.File]::WriteAllText(" + PowerShellSingleQuotedString(notLaunchedPath) + ", 'not-launched', [Text.Encoding]::ASCII); exit 1"},
				}
			}
			return ResolvedCommand{
				Executable: "/bin/sh",
				Args:       []string{"-c", "printf 'not-launched' > \"$1\"; exit 1", "sh", notLaunchedPath},
			}
		}

		var (
			mu            sync.Mutex
			cleanupCalled bool
		)
		pm := NewProcessManager(ProcessManagerOptions{
			TerminationGrace: 500 * time.Millisecond,
			PrepareWindowsAdmin: func(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
				return declinedWrapper(), &WindowsAdminArtifacts{
					Mode:            "uac",
					RequestID:       "uac-declined",
					TempDir:         tempDir,
					ExitCodePath:    exitCodePath,
					CancelPath:      cancelPath,
					PIDPath:         pidPath,
					NotLaunchedPath: notLaunchedPath,
					CancelGrace:     120 * time.Millisecond,
					Cleanup: func() {
						mu.Lock()
						cleanupCalled = true
						mu.Unlock()
						_ = os.RemoveAll(tempDir)
					},
				}, nil
			},
		})

		handle, err := pm.Start(context.Background(), "ignored-tool", nil, RunOptions{RequiresAdmin: true})
		if err != nil {
			t.Fatalf("Start: %v", err)
		}
		res, waitErr := handle.Wait()
		if waitErr != nil {
			t.Fatalf("Wait: %v", waitErr)
		}
		if res.ExitCode == nil || *res.ExitCode != 1 {
			t.Fatalf("expected wrapper exit code 1, got %+v", res.ExitCode)
		}
		select {
		case <-handle.Exited():
		case <-time.After(2 * time.Second):
			t.Fatalf("expected handle.Exited() to close when non-launch proof is present")
		}
		mu.Lock()
		gotCleanup := cleanupCalled
		mu.Unlock()
		if !gotCleanup {
			t.Fatalf("expected cleanup to run when non-launch proof is present")
		}
		if pm.ActiveCount() != 0 {
			t.Fatalf("expected ActiveCount == 0 after confirmed non-launch exit, got %d", pm.ActiveCount())
		}
		if _, err := os.Stat(tempDir); !os.IsNotExist(err) {
			t.Fatalf("expected tempDir removed after confirmed non-launch exit, stat err=%v", err)
		}
	})

	t.Run("HasNotLaunchedProof rejects conflicting pid or queued broker request files", func(t *testing.T) {
		dir := t.TempDir()
		queueDir := filepath.Join(dir, "queue")
		if err := os.MkdirAll(queueDir, 0o755); err != nil {
			t.Fatal(err)
		}
		notLaunchedPath := filepath.Join(dir, "req.not-launched")
		pidPath := filepath.Join(dir, "req.pid")
		reqPath := filepath.Join(queueDir, "req.pending.json")
		runningPath := filepath.Join(queueDir, "req.pending.running.json")

		if err := os.WriteFile(notLaunchedPath, []byte("not-launched"), 0o600); err != nil {
			t.Fatal(err)
		}
		artifacts := &WindowsAdminArtifacts{
			Mode:            windowsAdminScheduledTaskMode,
			PIDPath:         pidPath,
			NotLaunchedPath: notLaunchedPath,
			RequestPath:     reqPath,
		}
		if !artifacts.HasNotLaunchedProof() {
			t.Fatalf("expected HasNotLaunchedProof == true with only notLaunchedPath present")
		}
		if err := os.WriteFile(pidPath, []byte("1234"), 0o600); err != nil {
			t.Fatal(err)
		}
		if artifacts.HasNotLaunchedProof() {
			t.Fatalf("expected HasNotLaunchedProof == false when pidPath exists")
		}
		_ = os.Remove(pidPath)

		if err := os.WriteFile(reqPath, []byte("{}"), 0o600); err != nil {
			t.Fatal(err)
		}
		if artifacts.HasNotLaunchedProof() {
			t.Fatalf("expected HasNotLaunchedProof == false when pending request exists")
		}
		_ = os.Remove(reqPath)

		if err := os.WriteFile(runningPath, []byte("{}"), 0o600); err != nil {
			t.Fatal(err)
		}
		if artifacts.HasNotLaunchedProof() {
			t.Fatalf("expected HasNotLaunchedProof == false when running request exists")
		}
		_ = os.Remove(runningPath)
		if !artifacts.HasNotLaunchedProof() {
			t.Fatalf("expected HasNotLaunchedProof == true once conflicting files are gone")
		}
	})
}

func TestHasStaleSetupTools(t *testing.T) {
	bundleDir := t.TempDir()
	appDataDir := t.TempDir()
	wsDir := t.TempDir()

	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(scriptsDir, "release-tag.txt"), []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	binPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "bin", "wgsextract")
	markerPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", ".wgsextract-release-tag")
	pixiPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", "pixi.toml")

	manifest := &BundleManifest{
		ID: "wgs-extract",
		Setup: &SetupSection{
			Steps: []SetupStep{
				{
					ID:                    "install",
					Kind:                  "setupScript",
					Value:                 "scripts/setup.sh",
					ToolVersionFile:       "scripts/release-tag.txt",
					InstalledVersionFile:  "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag",
					LegacyPixiVersionFile: "{{appData}}/runtime/wgsextract-cli/app/pixi.toml",
				},
				{
					ID:    "cli",
					Kind:  "pathTool",
					Value: "{{appData}}/runtime/wgsextract-cli/bin/wgsextract",
				},
			},
		},
	}

	// Missing binary & marker -> stale.
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when runtime binary and marker are missing")
	}

	if err := os.MkdirAll(filepath.Dir(binPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(binPath, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(markerPath), 0o755); err != nil {
		t.Fatal(err)
	}

	// Outdated marker (0.14.2 vs 0.17.0) -> stale.
	if err := os.WriteFile(markerPath, []byte("v0.14.2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when installed marker v0.14.2 != v0.17.0")
	}

	// Legacy pixi.toml fallback when marker is absent.
	_ = os.Remove(markerPath)
	if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.14.2\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when legacy pixi.toml version is 0.14.2")
	}
	if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected fresh when legacy pixi.toml matches v0.17.0")
	}

	// Matching marker -> not stale.
	if err := os.WriteFile(markerPath, []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected fresh when binary and version marker both match v0.17.0")
	}
}

func TestInstalledToolVersionConfinedAndOfflineAware(t *testing.T) {
	newFixture := func(t *testing.T) (bundleDir, appDataDir, wsDir, markerPath, pixiPath, binPath string, step SetupStep, manifest *BundleManifest) {
		t.Helper()
		bundleDir = t.TempDir()
		appDataDir = t.TempDir()
		wsDir = t.TempDir()
		if err := os.MkdirAll(filepath.Join(bundleDir, "scripts"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(bundleDir, "scripts", "release-tag.txt"), []byte("v0.17.0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		binPath = filepath.Join(appDataDir, "runtime", "wgsextract-cli", "bin", "wgsextract")
		markerPath = filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", ".wgsextract-release-tag")
		pixiPath = filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", "pixi.toml")
		if err := os.MkdirAll(filepath.Dir(binPath), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(binPath, []byte("#!/bin/sh\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Dir(markerPath), 0o755); err != nil {
			t.Fatal(err)
		}
		step = SetupStep{
			ID:                    "install",
			Kind:                  "setupScript",
			Value:                 "scripts/setup.sh",
			ToolVersionFile:       "scripts/release-tag.txt",
			InstalledVersionFile:  "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag",
			LegacyPixiVersionFile: "{{appData}}/runtime/wgsextract-cli/app/pixi.toml",
		}
		manifest = &BundleManifest{
			ID: "wgs-extract",
			Setup: &SetupSection{
				Steps: []SetupStep{
					step,
					{ID: "cli", Kind: "pathTool", Value: "{{appData}}/runtime/wgsextract-cli/bin/wgsextract"},
				},
			},
		}
		return
	}

	t.Run("refuses symlink marker and symlink legacy pixi manifest", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("POSIX symlink test")
		}
		bundleDir, appDataDir, wsDir, markerPath, pixiPath, _, step, manifest := newFixture(t)
		outside := filepath.Join(t.TempDir(), "outside.txt")
		if err := os.WriteFile(outside, []byte("v0.17.0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		// Even with a valid legacy pixi.toml present, a symlink marker must be refused (not fall back).
		if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(outside, markerPath); err != nil {
			t.Fatal(err)
		}
		if got := InstalledToolVersion(step, bundleDir, wsDir, appDataDir); got != "" {
			t.Fatalf("expected symlink marker to be refused, got %q", got)
		}
		if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
			t.Fatalf("expected stale when marker is a symlink")
		}

		// Missing marker + symlink legacy pixi.toml must also be refused.
		_ = os.Remove(markerPath)
		_ = os.Remove(pixiPath)
		outsidePixi := filepath.Join(t.TempDir(), "outside-pixi.toml")
		if err := os.WriteFile(outsidePixi, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(outsidePixi, pixiPath); err != nil {
			t.Fatal(err)
		}
		if got := InstalledToolVersion(step, bundleDir, wsDir, appDataDir); got != "" {
			t.Fatalf("expected symlink legacy pixi.toml to be refused, got %q", got)
		}
		if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
			t.Fatalf("expected stale when legacy pixi.toml is a symlink")
		}
	})

	t.Run("refuses oversized marker and oversized legacy pixi manifest", func(t *testing.T) {
		bundleDir, appDataDir, wsDir, markerPath, pixiPath, _, step, manifest := newFixture(t)
		hugeMarker := append([]byte("v0.17.0\n"), bytes.Repeat([]byte(" "), int(maxVersionMarkerBytes)+64)...)
		if err := os.WriteFile(markerPath, hugeMarker, 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if got := InstalledToolVersion(step, bundleDir, wsDir, appDataDir); got != "" {
			t.Fatalf("expected oversized marker to be refused, got %q", got)
		}
		if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
			t.Fatalf("expected stale when marker exceeds size limit")
		}

		_ = os.Remove(markerPath)
		hugePixi := append([]byte("[workspace]\nversion = \"0.17.0\"\n# "), bytes.Repeat([]byte("a"), int(maxLegacyPixiBytes)+64)...)
		if err := os.WriteFile(pixiPath, hugePixi, 0o644); err != nil {
			t.Fatal(err)
		}
		if got := InstalledToolVersion(step, bundleDir, wsDir, appDataDir); got != "" {
			t.Fatalf("expected oversized legacy pixi.toml to be refused, got %q", got)
		}
		if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
			t.Fatalf("expected stale when legacy pixi.toml exceeds size limit")
		}
	})

	t.Run("refuses online-only marker, legacy pixi manifest, and pathTool without materializing", func(t *testing.T) {
		bundleDir, appDataDir, wsDir, markerPath, pixiPath, binPath, step, manifest := newFixture(t)
		if err := os.WriteFile(markerPath, []byte("v0.17.0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
			t.Fatal(err)
		}

		// Online-only marker -> refused (does not fall back to pixi.toml).
		markerOnline := func(_ context.Context, p string) (bool, error) {
			return filepath.Base(p) == ".wgsextract-release-tag", nil
		}
		if got := InstalledToolVersionWithOptions(context.Background(), step, bundleDir, wsDir, appDataDir, markerOnline); got != "" {
			t.Fatalf("expected online-only marker to be refused, got %q", got)
		}
		if !HasStaleSetupToolsWithOptions(context.Background(), manifest, bundleDir, wsDir, appDataDir, markerOnline) {
			t.Fatalf("expected stale when marker is online-only")
		}

		// Absent marker + online-only legacy pixi.toml -> refused.
		_ = os.Remove(markerPath)
		pixiOnline := func(_ context.Context, p string) (bool, error) {
			return filepath.Base(p) == "pixi.toml", nil
		}
		if got := InstalledToolVersionWithOptions(context.Background(), step, bundleDir, wsDir, appDataDir, pixiOnline); got != "" {
			t.Fatalf("expected online-only pixi.toml to be refused, got %q", got)
		}
		if !HasStaleSetupToolsWithOptions(context.Background(), manifest, bundleDir, wsDir, appDataDir, pixiOnline) {
			t.Fatalf("expected stale when legacy pixi.toml is online-only")
		}

		// Fresh marker + online-only pathTool -> stale.
		if err := os.WriteFile(markerPath, []byte("v0.17.0\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		binOnline := func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(binPath), nil
		}
		if !HasStaleSetupToolsWithOptions(context.Background(), manifest, bundleDir, wsDir, appDataDir, binOnline) {
			t.Fatalf("expected stale when pathTool binary is online-only")
		}
	})

	t.Run("does not treat cancelled or timed-out context during probing as stale tools", func(t *testing.T) {
		bundleDir, appDataDir, wsDir, markerPath, _, binPath, _, manifest := newFixture(t)
		if err := os.WriteFile(markerPath, []byte("v0.17.0\n"), 0o644); err != nil {
			t.Fatal(err)
		}

		// Already-cancelled context.
		preCanceled, cancelPre := context.WithCancel(context.Background())
		cancelPre()
		if HasStaleSetupToolsWithOptions(preCanceled, manifest, bundleDir, wsDir, appDataDir, nil) {
			t.Fatalf("expected pre-cancelled context not to report stale tools")
		}

		// Context cancelled mid-probe while checking the version marker.
		midCtx, cancelMid := context.WithCancel(context.Background())
		midProbe := func(c context.Context, p string) (bool, error) {
			if filepath.Base(p) == ".wgsextract-release-tag" {
				cancelMid()
				return false, c.Err()
			}
			return false, nil
		}
		if HasStaleSetupToolsWithOptions(midCtx, manifest, bundleDir, wsDir, appDataDir, midProbe) {
			t.Fatalf("expected mid-probe context cancellation not to report stale tools")
		}

		// Dataless probe returning context.DeadlineExceeded on pathTool.
		deadlineProbe := func(_ context.Context, p string) (bool, error) {
			if filepath.Clean(p) == filepath.Clean(binPath) {
				return false, context.DeadlineExceeded
			}
			return false, nil
		}
		if HasStaleSetupToolsWithOptions(context.Background(), manifest, bundleDir, wsDir, appDataDir, deadlineProbe) {
			t.Fatalf("expected context.DeadlineExceeded from dataless probe not to report stale tools")
		}
	})
}
