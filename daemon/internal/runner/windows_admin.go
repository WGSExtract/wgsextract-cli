package runner

import (
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

const (
	windowsAdminModeEnv           = "WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE"
	windowsAdminScheduledTaskMode = "scheduled-task"
	windowsAdminTaskEnv           = "WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK"
	windowsAdminQueueEnv          = "WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE"
)

// WindowsAdminSettings describes how an elevated Windows process is launched:
// either via interactive UAC ("uac") or the automated scheduled-task broker ("scheduled-task").
type WindowsAdminSettings struct {
	Mode           string
	TaskName       string
	QueueDirectory string
}

// ResolveWindowsAdminSettings reads WGSEXTRACT_GUI_WINDOWS_ADMIN_* from env (or os.Environ() when env is nil).
func ResolveWindowsAdminSettings(env []string) (WindowsAdminSettings, error) {
	if env == nil {
		env = os.Environ()
	}
	mode := lookupEnvSlice(env, windowsAdminModeEnv)
	if mode != windowsAdminScheduledTaskMode {
		return WindowsAdminSettings{Mode: "uac"}, nil
	}
	taskName := lookupEnvSlice(env, windowsAdminTaskEnv)
	queueDir := lookupEnvSlice(env, windowsAdminQueueEnv)
	if taskName == "" || queueDir == "" {
		return WindowsAdminSettings{}, fmt.Errorf(
			"%s=%s requires %s and %s.",
			windowsAdminModeEnv,
			windowsAdminScheduledTaskMode,
			windowsAdminTaskEnv,
			windowsAdminQueueEnv,
		)
	}
	return WindowsAdminSettings{
		Mode:           windowsAdminScheduledTaskMode,
		TaskName:       taskName,
		QueueDirectory: queueDir,
	}, nil
}

func lookupEnvSlice(env []string, key string) string {
	val := ""
	for _, entry := range env {
		k, v, ok := strings.Cut(entry, "=")
		if ok && strings.EqualFold(k, key) {
			val = v
		}
	}
	return val
}

// PowerShellSingleQuotedString escapes value as a PowerShell single-quoted string literal.
func PowerShellSingleQuotedString(value string) string {
	return "'" + strings.ReplaceAll(value, "'", "''") + "'"
}

// WindowsCommandLine joins arguments into a Windows CreateProcess-compatible command line.
func WindowsCommandLine(args []string) string {
	if len(args) == 0 {
		return ""
	}
	quoted := make([]string, len(args))
	for i, arg := range args {
		quoted[i] = WindowsCommandLineArgument(arg)
	}
	return strings.Join(quoted, " ")
}

// WindowsCommandLineArgument quotes a single Windows command-line argument matching windows-admin.ts.
func WindowsCommandLineArgument(value string) string {
	if !strings.ContainsAny(value, " \t\n\v\"") {
		return value
	}
	var b strings.Builder
	b.Grow(len(value) + 2)
	b.WriteByte('"')
	backslashes := 0
	for i := 0; i < len(value); i++ {
		ch := value[i]
		switch ch {
		case '\\':
			backslashes++
		case '"':
			for j := 0; j < backslashes*2+1; j++ {
				b.WriteByte('\\')
			}
			b.WriteByte('"')
			backslashes = 0
		default:
			for j := 0; j < backslashes; j++ {
				b.WriteByte('\\')
			}
			b.WriteByte(ch)
			backslashes = 0
		}
	}
	for j := 0; j < backslashes*2; j++ {
		b.WriteByte('\\')
	}
	b.WriteByte('"')
	return b.String()
}

// WindowsAdminLauncherScript generates the elevated launch.ps1 script that runs cmd and records stdout/stderr/exit-code.
func WindowsAdminLauncherScript(
	cmd ResolvedCommand,
	elevatedEnv map[string]string,
	stdoutPath, stderrPath, exitCodePath string,
) string {
	lines := []string{"$ErrorActionPreference = 'Stop'"}
	if len(elevatedEnv) > 0 {
		keys := make([]string, 0, len(elevatedEnv))
		for k := range elevatedEnv {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, key := range keys {
			lines = append(lines, fmt.Sprintf(
				"Set-Item -LiteralPath %s -Value %s",
				PowerShellSingleQuotedString("Env:\\"+key),
				PowerShellSingleQuotedString(elevatedEnv[key]),
			))
		}
	}
	lines = append(lines,
		"$previousErrorActionPreference = $ErrorActionPreference",
		"try {",
		fmt.Sprintf("  $process = Start-Process -FilePath %s `", PowerShellSingleQuotedString(cmd.Executable)),
		fmt.Sprintf("    -ArgumentList %s `", PowerShellSingleQuotedString(WindowsCommandLine(cmd.Args))),
		fmt.Sprintf("    -RedirectStandardOutput %s `", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("    -RedirectStandardError %s `", PowerShellSingleQuotedString(stderrPath)),
		"    -PassThru `",
		"    -NoNewWindow",
		// Without a cached handle, ExitCode reads as $null once the process has exited.
		"  $null = $process.Handle",
		"  $process.WaitForExit()",
		"  $exitCode = if ($process.ExitCode -is [int]) { $process.ExitCode } else { [Console]::Error.WriteLine('Admin command exit code was unavailable.'); 1 }",
		"} catch {",
		fmt.Sprintf("  $_ | Out-File -FilePath %s -Append -Encoding utf8", PowerShellSingleQuotedString(stderrPath)),
		"  $exitCode = 1",
		"} finally {",
		"  $ErrorActionPreference = $previousErrorActionPreference",
		"}",
		fmt.Sprintf("Set-Content -LiteralPath %s -Value $exitCode -Encoding ascii", PowerShellSingleQuotedString(exitCodePath)),
		"exit $exitCode",
		"",
	)
	return strings.Join(lines, "\n")
}

// WindowsAdminWrapperScript generates the unprivileged PowerShell wrapper that triggers the elevated
// launcher (via UAC or the scheduled-task broker), streams its stdout/stderr files, and returns its exit code.
func WindowsAdminWrapperScript(
	launcherPath, stdoutPath, stderrPath, exitCodePath, workingDirectory string,
	settings WindowsAdminSettings,
	timeout time.Duration,
) (string, error) {
	if settings.Mode == "" {
		settings.Mode = "uac"
	}
	startLines, err := windowsAdminStartScript(settings, launcherPath, stderrPath, exitCodePath, workingDirectory)
	if err != nil {
		return "", err
	}
	waitLines := windowsAdminWaitScript(settings, exitCodePath)

	hasTimeout := timeout > 0
	timeoutSeconds := 0
	if hasTimeout {
		timeoutSeconds = int(math.Max(1, math.Ceil(timeout.Seconds())))
	}

	lines := []string{
		"$ErrorActionPreference = 'Stop'",
		"$fileEncoding = [System.Text.UTF8Encoding]::new($false)",
		"[long]$stdoutPosition = 0",
		"[long]$stderrPosition = 0",
	}
	if hasTimeout {
		lines = append(lines, fmt.Sprintf("$deadline = (Get-Date).AddSeconds(%d)", timeoutSeconds))
	}
	lines = append(lines,
		"function Write-NewFileContent {",
		"  param([string]$Path, [ref]$Position, [bool]$IsError)",
		"  if (-not (Test-Path -LiteralPath $Path)) { return }",
		"  $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)",
		"  try {",
		"    if ($stream.Length -le $Position.Value) { return }",
		"    $stream.Position = $Position.Value",
		"    while ($stream.Position -lt $stream.Length) {",
		"      $count = [int][Math]::Min(65536, $stream.Length - $stream.Position)",
		"      $buffer = New-Object byte[] $count",
		"      $read = $stream.Read($buffer, 0, $count)",
		"      if ($read -le 0) { break }",
		"      $offset = if ($Position.Value -eq 0 -and $read -ge 3 -and $buffer[0] -eq 0xef -and $buffer[1] -eq 0xbb -and $buffer[2] -eq 0xbf) { 3 } else { 0 }",
		"      $Position.Value = $stream.Position",
		"      $text = $fileEncoding.GetString($buffer, $offset, $read - $offset)",
		"      if ($IsError) { [Console]::Error.Write($text) } else { [Console]::Out.Write($text) }",
		"    }",
		"  } finally {",
		"    $stream.Dispose()",
		"  }",
		"}",
		"try {",
	)
	for _, line := range startLines {
		lines = append(lines, "  "+line)
	}
	lines = append(lines,
		"  do {",
		"    Start-Sleep -Milliseconds 200",
		fmt.Sprintf("    Write-NewFileContent -Path %s -Position ([ref]$stdoutPosition) -IsError $false", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("    Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -IsError $true", PowerShellSingleQuotedString(stderrPath)),
	)
	for _, line := range waitLines {
		lines = append(lines, "    "+line)
	}
	if hasTimeout {
		lines = append(lines, "    if (-not $adminCommandCompleted -and (Get-Date) -ge $deadline) { throw 'Admin command did not complete before the process timeout.' }")
	}
	lines = append(lines,
		"  } while (-not $adminCommandCompleted)",
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stdoutPosition) -IsError $false", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -IsError $true", PowerShellSingleQuotedString(stderrPath)),
		"} catch {",
		fmt.Sprintf("  $_ | Out-File -FilePath %s -Append -Encoding utf8", PowerShellSingleQuotedString(stderrPath)),
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -IsError $true", PowerShellSingleQuotedString(stderrPath)),
		"  exit 1",
		"}",
		fmt.Sprintf(
			"$exitCode = if (Test-Path -LiteralPath %s) { [int]([IO.File]::ReadAllText(%s, [System.Text.Encoding]::ASCII).Trim()) } elseif ($null -ne $process -and $process.ExitCode -is [int]) { $process.ExitCode } else { [Console]::Error.WriteLine('Admin command did not write an exit code.'); 1 }",
			PowerShellSingleQuotedString(exitCodePath),
			PowerShellSingleQuotedString(exitCodePath),
		),
		"exit $exitCode",
	)
	return strings.Join(lines, "\n"), nil
}

func windowsAdminStartScript(
	settings WindowsAdminSettings,
	launcherPath, stderrPath, exitCodePath, workingDirectory string,
) ([]string, error) {
	if settings.Mode == windowsAdminScheduledTaskMode {
		if settings.TaskName == "" || settings.QueueDirectory == "" {
			return nil, fmt.Errorf("Scheduled-task admin mode requires a task name and queue directory.")
		}
		lines := []string{
			fmt.Sprintf("$requestDirectory = %s", PowerShellSingleQuotedString(settings.QueueDirectory)),
			"New-Item -ItemType Directory -Force -Path $requestDirectory | Out-Null",
			"$requestId = [guid]::NewGuid().ToString('N')",
			"$requestPath = Join-Path $requestDirectory ($requestId + '.pending.json')",
			"$request = [ordered]@{",
			fmt.Sprintf("  launcherPath = %s", PowerShellSingleQuotedString(launcherPath)),
			fmt.Sprintf("  stderrPath = %s", PowerShellSingleQuotedString(stderrPath)),
			fmt.Sprintf("  exitCodePath = %s", PowerShellSingleQuotedString(exitCodePath)),
		}
		if workingDirectory != "" {
			lines = append(lines, fmt.Sprintf("  workingDirectory = %s", PowerShellSingleQuotedString(workingDirectory)))
		}
		lines = append(lines,
			"}",
			"Set-Content -LiteralPath $requestPath -Value (($request | ConvertTo-Json -Depth 4) + \"`n\") -Encoding utf8",
			"$process = $null",
			fmt.Sprintf("& schtasks.exe /Run /TN %s | Out-Null", PowerShellSingleQuotedString(settings.TaskName)),
			fmt.Sprintf("if ($LASTEXITCODE -ne 0) { throw %s }", PowerShellSingleQuotedString(fmt.Sprintf("Could not trigger scheduled admin task '%s'.", settings.TaskName))),
		)
		return lines, nil
	}

	parts := []string{
		"$process = Start-Process -FilePath 'powershell.exe'",
		fmt.Sprintf("  -ArgumentList %s", PowerShellSingleQuotedString(WindowsCommandLine([]string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-File", launcherPath}))),
		"  -Verb RunAs",
		"  -PassThru",
	}
	if workingDirectory != "" {
		parts = append(parts, fmt.Sprintf("  -WorkingDirectory %s", PowerShellSingleQuotedString(workingDirectory)))
	}
	joined := strings.Join(parts, " `\n")
	return strings.Split(joined, "\n"), nil
}

func windowsAdminWaitScript(settings WindowsAdminSettings, exitCodePath string) []string {
	if settings.Mode == windowsAdminScheduledTaskMode {
		return []string{
			fmt.Sprintf("$adminCommandCompleted = Test-Path -LiteralPath %s", PowerShellSingleQuotedString(exitCodePath)),
		}
	}
	return []string{
		"$process.Refresh()",
		"$adminCommandCompleted = $process.HasExited",
		"if ($adminCommandCompleted) { $process.WaitForExit() }",
	}
}

// PrepareWindowsAdminCommand stages the elevated launcher script in a temporary directory
// and returns the PowerShell wrapper command plus a cleanup callback that removes the temp directory.
func PrepareWindowsAdminCommand(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, func(), error) {
	settings, err := ResolveWindowsAdminSettings(opts.Env)
	if err != nil {
		return ResolvedCommand{}, nil, err
	}
	tempRoot, err := os.MkdirTemp("", "wgsextract-gui-admin-*")
	if err != nil {
		return ResolvedCommand{}, nil, err
	}
	cleanup := func() {
		if rmErr := os.RemoveAll(tempRoot); rmErr != nil {
			fmt.Fprintf(os.Stderr, "Could not clean up elevated process artifacts: %v\n", rmErr)
		}
	}

	launcherPath := filepath.Join(tempRoot, "launch.ps1")
	stdoutPath := filepath.Join(tempRoot, "stdout.txt")
	stderrPath := filepath.Join(tempRoot, "stderr.txt")
	exitCodePath := filepath.Join(tempRoot, "exit-code.txt")

	// Windows PowerShell 5.1 reads BOM-less scripts using the system code page.
	launcher := WindowsAdminLauncherScript(cmd, opts.ElevatedEnv, stdoutPath, stderrPath, exitCodePath)
	if err := os.WriteFile(launcherPath, append([]byte{0xEF, 0xBB, 0xBF}, []byte(launcher)...), 0o600); err != nil {
		cleanup()
		return ResolvedCommand{}, nil, err
	}

	wrapper, err := WindowsAdminWrapperScript(launcherPath, stdoutPath, stderrPath, exitCodePath, opts.Cwd, settings, opts.Timeout)
	if err != nil {
		cleanup()
		return ResolvedCommand{}, nil, err
	}

	return ResolvedCommand{
		Executable: "powershell.exe",
		Args:       []string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", wrapper},
	}, cleanup, nil
}
