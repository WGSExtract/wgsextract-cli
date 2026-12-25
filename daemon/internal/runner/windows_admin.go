package runner

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	windowsAdminModeEnv           = "WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE"
	windowsAdminScheduledTaskMode = "scheduled-task"
	windowsAdminTaskEnv           = "WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK"
	windowsAdminQueueEnv          = "WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE"
	defaultElevatedCancelGrace    = 5 * time.Second
	defaultElevatedCancelPoll     = 50 * time.Millisecond
	// Leave time for a cold taskkill launch and wrapper exit before the desktop deadline.
	elevatedWrapperStopBudget = 2 * time.Second
)

// WindowsAdminSettings describes how an elevated Windows process is launched:
// either via interactive UAC ("uac") or the automated scheduled-task broker ("scheduled-task").
type WindowsAdminSettings struct {
	Mode           string
	TaskName       string
	QueueDirectory string
}

// WindowsAdminArtifacts holds staged file paths and cancellation hooks for an elevated Windows run.
type WindowsAdminArtifacts struct {
	Mode            string
	RequestID       string
	TempDir         string
	LauncherPath    string
	StdoutPath      string
	StderrPath      string
	ExitCodePath    string
	CancelPath      string
	PIDPath         string
	NotLaunchedPath string
	RequestPath     string
	CancelGrace     time.Duration
	Cleanup         func()
}

// SignalCancel atomically creates the cancel sentinel file so the elevated launcher or
// scheduled-task broker terminates or skips the elevated command cleanly.
func (a *WindowsAdminArtifacts) SignalCancel() error {
	if a == nil || a.CancelPath == "" {
		return nil
	}
	tmpPath := a.CancelPath + ".tmp"
	if err := os.WriteFile(tmpPath, []byte("cancelled\n"), 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, a.CancelPath); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	return nil
}

// HasValidExitCode reports whether ExitCodePath exists and contains a strict ASCII integer.
func (a *WindowsAdminArtifacts) HasValidExitCode() bool {
	if a == nil || a.ExitCodePath == "" {
		return false
	}
	_, ok := ParseAdminExitCodeFile(a.ExitCodePath)
	return ok
}

// HasQueuedRequest reports whether a scheduled-task broker request file is still present
// in the queue directory (either pending or running).
func (a *WindowsAdminArtifacts) HasQueuedRequest() bool {
	if a == nil || a.RequestPath == "" {
		return false
	}
	if _, err := os.Stat(a.RequestPath); err == nil {
		return true
	}
	// Match windows-admin-task-broker.ps1:
	// [System.IO.Path]::ChangeExtension($pendingRequest.FullName, ".running.json")
	runningPath := strings.TrimSuffix(a.RequestPath, filepath.Ext(a.RequestPath)) + ".running.json"
	if runningPath != a.RequestPath {
		if _, err := os.Stat(runningPath); err == nil {
			return true
		}
	}
	return false
}

// HasNotLaunchedProof reports whether the wrapper affirmatively recorded that the elevated
// launch failed before any elevated process or queued broker request was started.
func (a *WindowsAdminArtifacts) HasNotLaunchedProof() bool {
	if a == nil || a.NotLaunchedPath == "" {
		return false
	}
	if _, err := os.Stat(a.NotLaunchedPath); err != nil {
		return false
	}
	if a.PIDPath != "" {
		if _, err := os.Stat(a.PIDPath); err == nil {
			return false
		}
	}
	if a.HasQueuedRequest() {
		return false
	}
	return true
}

// ConfirmedCompleteOrNeverLaunched reports whether it is safe to remove active tracking,
// close Exited(), and delete staged elevated artifacts after the wrapper exits:
// either the elevated launcher/broker affirmatively published a valid numeric exit code,
// or the wrapper affirmatively proved the elevated launch never occurred.
func (a *WindowsAdminArtifacts) ConfirmedCompleteOrNeverLaunched() bool {
	if a == nil {
		return true
	}
	return a.HasValidExitCode() || a.HasNotLaunchedProof()
}

// ParseAdminExitCodeFile reads path and parses a strict ASCII integer matching ^-?\d+$.
func ParseAdminExitCodeFile(path string) (int, bool) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	return ParseAdminExitCodeText(string(raw))
}

// ParseAdminExitCodeText trims raw and parses a strict 32-bit signed ASCII integer matching ^-?\d+$.
func ParseAdminExitCodeText(raw string) (int, bool) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return 0, false
	}
	start := 0
	if trimmed[0] == '-' {
		if len(trimmed) == 1 {
			return 0, false
		}
		start = 1
	}
	for i := start; i < len(trimmed); i++ {
		if trimmed[i] < '0' || trimmed[i] > '9' {
			return 0, false
		}
	}
	val, err := strconv.ParseInt(trimmed, 10, 32)
	if err != nil {
		return 0, false
	}
	return int(val), true
}

func newWindowsAdminRequestID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(b[:]), nil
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

// WindowsCommandLineArgument quotes a single Windows command-line argument matching Windows CommandLineToArgvW rules.
func WindowsCommandLineArgument(value string) string {
	if value == "" {
		return `""`
	}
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

// WindowsAdminLauncherScript generates the elevated launch.ps1 script that runs cmd,
// publishes its child PID atomically, honors cancelPath, and publishes exitCodePath atomically.
func WindowsAdminLauncherScript(
	cmd ResolvedCommand,
	elevatedEnv map[string]string,
	stdoutPath, stderrPath, exitCodePath, cancelPath, pidPath string,
) string {
	lines := []string{
		"$ErrorActionPreference = 'Stop'",
		"function Write-AtomicAsciiFile {",
		"  param([string]$Path, [string]$Value)",
		"  if (-not $Path) { return }",
		"  $tmpPath = \"$Path.tmp\"",
		"  [System.IO.File]::WriteAllText($tmpPath, $Value, [System.Text.Encoding]::ASCII)",
		"  Move-Item -LiteralPath $tmpPath -Destination $Path -Force",
		"}",
	}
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
		fmt.Sprintf("$cancelPath = %s", PowerShellSingleQuotedString(cancelPath)),
		fmt.Sprintf("$pidPath = %s", PowerShellSingleQuotedString(pidPath)),
		"$exitCode = 1",
		"$cancelled = $false",
		"$publishExitCode = $true",
		"$process = $null",
		"$childPid = $null",
		"$exited = $false",
		"try {",
		"  if ($cancelPath -ne '' -and (Test-Path -LiteralPath $cancelPath)) {",
		"    $cancelled = $true",
		"    $exitCode = 125",
		"  } else {",
		fmt.Sprintf("    $process = Start-Process -FilePath %s `", PowerShellSingleQuotedString(cmd.Executable)),
		fmt.Sprintf("      -ArgumentList %s `", PowerShellSingleQuotedString(WindowsCommandLine(cmd.Args))),
		fmt.Sprintf("      -RedirectStandardOutput %s `", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("      -RedirectStandardError %s `", PowerShellSingleQuotedString(stderrPath)),
		"      -PassThru `",
		"      -NoNewWindow",
		// Without a cached handle, ExitCode reads as $null once the process has exited.
		"    $null = $process.Handle",
		"    $childPid = $process.Id",
		"    if ($pidPath -ne '' -and $childPid -is [int] -and $childPid -ge 2 -and $childPid -le 0x7fffffff) {",
		"      Write-AtomicAsciiFile -Path $pidPath -Value ([string]$childPid)",
		"    }",
		"    while (-not $process.WaitForExit(200)) {",
		"      if ($cancelPath -ne '' -and (Test-Path -LiteralPath $cancelPath)) {",
		"        $cancelled = $true",
		"        $ErrorActionPreference = 'SilentlyContinue'",
		"        if ($childPid -is [int] -and $childPid -ge 2 -and $childPid -le 0x7fffffff) {",
		"          try { & taskkill.exe /PID $childPid /T /F 2>$null | Out-Null } catch {}",
		"          try {",
		"            if (-not $process.HasExited) {",
		"              Stop-Process -Id $childPid -Force -ErrorAction SilentlyContinue",
		"            }",
		"          } catch {}",
		"          try {",
		"            if (-not $process.HasExited) {",
		"              $process.Kill()",
		"            }",
		"          } catch {}",
		"        }",
		"        $exited = $process.WaitForExit(5000)",
		"        try { $process.Refresh() } catch {}",
		"        break",
		"      }",
		"    }",
		"    if ($cancelled) {",
		"      if ($exited -and $process.HasExited) {",
		"        $exitCode = 125",
		"      } else {",
		"        $publishExitCode = $false",
		"        $exitCode = 1",
		fmt.Sprintf("        'Elevated command did not exit after cancellation' | Out-File -FilePath %s -Append -Encoding utf8", PowerShellSingleQuotedString(stderrPath)),
		"        [Console]::Error.WriteLine('Elevated command did not exit after cancellation')",
		"      }",
		"    } else {",
		"      $process.WaitForExit()",
		"      $exitCode = if ($process.ExitCode -is [int]) { $process.ExitCode } else { [Console]::Error.WriteLine('Admin command exit code was unavailable.'); 1 }",
		"    }",
		"  }",
		"} catch {",
		fmt.Sprintf("  try { $_ | Out-File -FilePath %s -Append -Encoding utf8 } catch {}", PowerShellSingleQuotedString(stderrPath)),
		"  if ($null -ne $process) {",
		"    $childConfirmedDead = $false",
		"    try { $process.Refresh() } catch {}",
		"    try { $childConfirmedDead = [bool]$process.HasExited } catch {}",
		"    if (-not $childConfirmedDead) {",
		"      $ErrorActionPreference = 'SilentlyContinue'",
		"      if ($null -eq $childPid) {",
		"        try { $childPid = $process.Id } catch {}",
		"      }",
		"      if ($childPid -is [int] -and $childPid -ge 2 -and $childPid -le 0x7fffffff) {",
		"        try { & taskkill.exe /PID $childPid /T /F 2>$null | Out-Null } catch {}",
		"        try {",
		"          if (-not $process.HasExited) {",
		"            Stop-Process -Id $childPid -Force -ErrorAction SilentlyContinue",
		"          }",
		"        } catch {}",
		"      }",
		"      try {",
		"        if (-not $process.HasExited) {",
		"          $process.Kill()",
		"        }",
		"      } catch {}",
		"      $catchExited = $false",
		"      try { $catchExited = [bool]$process.WaitForExit(5000) } catch {}",
		"      try { $process.Refresh() } catch {}",
		"      try { $childConfirmedDead = ($catchExited -and [bool]$process.HasExited) } catch { $childConfirmedDead = $false }",
		"    }",
		"    if (-not $childConfirmedDead) {",
		"      $publishExitCode = $false",
		"      $errMsg = if ($cancelled) { 'Elevated command did not exit after cancellation' } else { 'Elevated command remained alive after launcher failure' }",
		fmt.Sprintf("      try { $errMsg | Out-File -FilePath %s -Append -Encoding utf8 } catch {}", PowerShellSingleQuotedString(stderrPath)),
		"      [Console]::Error.WriteLine($errMsg)",
		"    }",
		"  }",
		"  $exitCode = 1",
		"} finally {",
		"  $ErrorActionPreference = $previousErrorActionPreference",
		"}",
		"if ($publishExitCode) {",
		fmt.Sprintf("  Write-AtomicAsciiFile -Path %s -Value ([string]$exitCode)", PowerShellSingleQuotedString(exitCodePath)),
		"}",
		"exit $exitCode",
		"",
	)
	return strings.Join(lines, "\n")
}

// WindowsAdminWrapperScript generates the unprivileged PowerShell wrapper that triggers the elevated
// launcher (via UAC or the scheduled-task broker), streams its stdout/stderr files with stateful
// UTF-8 decoding, validates exitCodePath strictly, records notLaunchedPath if launch fails before
// spawning/queuing, and returns its exit code.
func WindowsAdminWrapperScript(
	launcherPath, stdoutPath, stderrPath, exitCodePath, cancelPath, pidPath, notLaunchedPath, requestID, workingDirectory string,
	settings WindowsAdminSettings,
	timeout time.Duration,
) (string, error) {
	if settings.Mode == "" {
		settings.Mode = "uac"
	}
	startLines, err := windowsAdminStartScript(settings, launcherPath, stderrPath, exitCodePath, cancelPath, pidPath, requestID, workingDirectory)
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
		"$stdoutDecoder = $fileEncoding.GetDecoder()",
		"$stderrDecoder = $fileEncoding.GetDecoder()",
		"[long]$stdoutPosition = 0",
		"[long]$stderrPosition = 0",
		fmt.Sprintf("$cancelPath = %s", PowerShellSingleQuotedString(cancelPath)),
		fmt.Sprintf("$notLaunchedPath = %s", PowerShellSingleQuotedString(notLaunchedPath)),
		"$elevatedLaunchStarted = $false",
		"$process = $null",
	}
	if hasTimeout {
		lines = append(lines, fmt.Sprintf("$deadline = (Get-Date).AddSeconds(%d)", timeoutSeconds))
	}
	lines = append(lines,
		"function Write-AtomicAsciiFile {",
		"  param([string]$Path, [string]$Value)",
		"  if (-not $Path) { return }",
		"  $tmpPath = \"$Path.tmp\"",
		"  [System.IO.File]::WriteAllText($tmpPath, $Value, [System.Text.Encoding]::ASCII)",
		"  Move-Item -LiteralPath $tmpPath -Destination $Path -Force",
		"}",
		"function Try-ReadExitCode {",
		"  param([string]$Path, [ref]$Code)",
		"  if (-not (Test-Path -LiteralPath $Path)) { return $false }",
		"  for ($attempt = 0; $attempt -lt 5; $attempt++) {",
		"    try {",
		"      $raw = [IO.File]::ReadAllText($Path, [System.Text.Encoding]::ASCII)",
		"      if ($null -eq $raw) { return $false }",
		"      $trimmed = $raw.Trim()",
		"      if ($trimmed -notmatch '^-?\\d+$') { return $false }",
		"      $parsed = 0",
		"      if ([int]::TryParse($trimmed, [System.Globalization.NumberStyles]::AllowLeadingSign, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$parsed)) {",
		"        $Code.Value = $parsed",
		"        return $true",
		"      }",
		"      return $false",
		"    } catch [System.IO.IOException] {",
		"      if ($attempt -ge 4) { return $false }",
		"      Start-Sleep -Milliseconds 50",
		"    }",
		"  }",
		"  return $false",
		"}",
		"function Write-Utf8ConsoleText {",
		"  param([string]$Text, [bool]$IsError)",
		"  $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)",
		"  $output = if ($IsError) { [Console]::OpenStandardError() } else { [Console]::OpenStandardOutput() }",
		"  $output.Write($bytes, 0, $bytes.Length)",
		"  $output.Flush()",
		"}",
		"function Write-NewFileContent {",
		"  param([string]$Path, [ref]$Position, [System.Text.Decoder]$Decoder, [bool]$IsError, [bool]$Flush = $false)",
		"  if (Test-Path -LiteralPath $Path) {",
		"    $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)",
		"    try {",
		"      if ($stream.Length -gt $Position.Value) {",
		"        $stream.Position = $Position.Value",
		"        while ($stream.Position -lt $stream.Length) {",
		"          $count = [int][Math]::Min(65536, $stream.Length - $stream.Position)",
		"          $buffer = New-Object byte[] $count",
		"          $read = $stream.Read($buffer, 0, $count)",
		"          if ($read -le 0) { break }",
		"          $offset = if ($Position.Value -eq 0 -and $read -ge 3 -and $buffer[0] -eq 0xef -and $buffer[1] -eq 0xbb -and $buffer[2] -eq 0xbf) { 3 } else { 0 }",
		"          $Position.Value = $stream.Position",
		"          $byteCount = $read - $offset",
		"          if ($byteCount -gt 0) {",
		"            $charCount = $Decoder.GetCharCount($buffer, $offset, $byteCount, $false)",
		"            $chars = New-Object char[] ([Math]::Max($charCount, 1))",
		"            $written = $Decoder.GetChars($buffer, $offset, $byteCount, $chars, 0, $false)",
		"            if ($written -gt 0) {",
		"              $text = [string]::new($chars, 0, $written)",
		"              Write-Utf8ConsoleText -Text $text -IsError $IsError",
		"            }",
		"          }",
		"        }",
		"      }",
		"    } finally {",
		"      $stream.Dispose()",
		"    }",
		"  }",
		"  if ($Flush) {",
		"    $empty = New-Object byte[] 0",
		"    $charCount = $Decoder.GetCharCount($empty, 0, 0, $true)",
		"    $chars = New-Object char[] ([Math]::Max($charCount, 1))",
		"    $written = $Decoder.GetChars($empty, 0, 0, $chars, 0, $true)",
		"    if ($written -gt 0) {",
		"      $text = [string]::new($chars, 0, $written)",
		"      Write-Utf8ConsoleText -Text $text -IsError $IsError",
		"    }",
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
		fmt.Sprintf("    Write-NewFileContent -Path %s -Position ([ref]$stdoutPosition) -Decoder $stdoutDecoder -IsError $false", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("    Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -Decoder $stderrDecoder -IsError $true", PowerShellSingleQuotedString(stderrPath)),
	)
	for _, line := range waitLines {
		lines = append(lines, "    "+line)
	}
	if hasTimeout {
		lines = append(lines,
			"    if (-not $adminCommandCompleted -and (Get-Date) -ge $deadline) {",
			"      if ($cancelPath -ne '') {",
			"        Write-AtomicAsciiFile -Path $cancelPath -Value 'timeout'",
			"        $cancelDeadline = (Get-Date).AddSeconds(5)",
			"        $cancelledCode = 0",
			fmt.Sprintf("        while (-not (Try-ReadExitCode -Path %s -Code ([ref]$cancelledCode)) -and (Get-Date) -lt $cancelDeadline) {", PowerShellSingleQuotedString(exitCodePath)),
			"          Start-Sleep -Milliseconds 100",
			"        }",
			"      }",
			"      throw 'Admin command did not complete before the process timeout.'",
			"    }",
		)
	}
	lines = append(lines,
		"  } while (-not $adminCommandCompleted)",
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stdoutPosition) -Decoder $stdoutDecoder -IsError $false -Flush $true", PowerShellSingleQuotedString(stdoutPath)),
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -Decoder $stderrDecoder -IsError $true -Flush $true", PowerShellSingleQuotedString(stderrPath)),
		"} catch {",
		"  if (-not $elevatedLaunchStarted -and $null -eq $process -and $notLaunchedPath -ne '') {",
		"    try { Write-AtomicAsciiFile -Path $notLaunchedPath -Value 'not-launched' } catch {}",
		"  }",
		fmt.Sprintf("  $_ | Out-File -FilePath %s -Append -Encoding utf8", PowerShellSingleQuotedString(stderrPath)),
		fmt.Sprintf("  Write-NewFileContent -Path %s -Position ([ref]$stderrPosition) -Decoder $stderrDecoder -IsError $true -Flush $true", PowerShellSingleQuotedString(stderrPath)),
		"  exit 1",
		"}",
		"$resolvedExitCode = 0",
		fmt.Sprintf(
			"$exitCode = if (Try-ReadExitCode -Path %s -Code ([ref]$resolvedExitCode)) { $resolvedExitCode } elseif ($null -ne $process -and $process.ExitCode -is [int]) { $process.ExitCode } else { [Console]::Error.WriteLine('Admin command did not write a valid exit code.'); 1 }",
			PowerShellSingleQuotedString(exitCodePath),
		),
		"exit $exitCode",
	)
	return strings.Join(lines, "\n"), nil
}

func windowsAdminStartScript(
	settings WindowsAdminSettings,
	launcherPath, stderrPath, exitCodePath, cancelPath, pidPath, requestID, workingDirectory string,
) ([]string, error) {
	if settings.Mode == windowsAdminScheduledTaskMode {
		if settings.TaskName == "" || settings.QueueDirectory == "" {
			return nil, fmt.Errorf("Scheduled-task admin mode requires a task name and queue directory.")
		}
		requestIDLine := "$requestId = [guid]::NewGuid().ToString('N')"
		if requestID != "" {
			requestIDLine = fmt.Sprintf("$requestId = %s", PowerShellSingleQuotedString(requestID))
		}
		lines := []string{
			fmt.Sprintf("$requestDirectory = %s", PowerShellSingleQuotedString(settings.QueueDirectory)),
			"New-Item -ItemType Directory -Force -Path $requestDirectory | Out-Null",
			requestIDLine,
			"$requestPath = Join-Path $requestDirectory ($requestId + '.pending.json')",
			"$requestTmpPath = Join-Path $requestDirectory ($requestId + '.pending.tmp')",
			"$request = [ordered]@{",
			fmt.Sprintf("  launcherPath = %s", PowerShellSingleQuotedString(launcherPath)),
			fmt.Sprintf("  stderrPath = %s", PowerShellSingleQuotedString(stderrPath)),
			fmt.Sprintf("  exitCodePath = %s", PowerShellSingleQuotedString(exitCodePath)),
		}
		if cancelPath != "" {
			lines = append(lines, fmt.Sprintf("  cancelPath = %s", PowerShellSingleQuotedString(cancelPath)))
		}
		if pidPath != "" {
			lines = append(lines, fmt.Sprintf("  pidPath = %s", PowerShellSingleQuotedString(pidPath)))
		}
		if workingDirectory != "" {
			lines = append(lines, fmt.Sprintf("  workingDirectory = %s", PowerShellSingleQuotedString(workingDirectory)))
		}
		lines = append(lines,
			"}",
			"Set-Content -LiteralPath $requestTmpPath -Value (($request | ConvertTo-Json -Depth 4) + \"`n\") -Encoding utf8",
			"Move-Item -LiteralPath $requestTmpPath -Destination $requestPath -Force",
			"$elevatedLaunchStarted = $true",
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
	lines := strings.Split(joined, "\n")
	lines = append(lines, "$elevatedLaunchStarted = $true")
	return lines, nil
}

func windowsAdminWaitScript(settings WindowsAdminSettings, exitCodePath string) []string {
	if settings.Mode == windowsAdminScheduledTaskMode {
		return []string{
			"$parsedExitCode = 0",
			fmt.Sprintf("$adminCommandCompleted = Try-ReadExitCode -Path %s -Code ([ref]$parsedExitCode)", PowerShellSingleQuotedString(exitCodePath)),
		}
	}
	return []string{
		"$process.Refresh()",
		"$adminCommandCompleted = $process.HasExited",
		"if ($adminCommandCompleted) { $process.WaitForExit() }",
	}
}

// PrepareWindowsAdminCommandWithArtifacts stages the elevated launcher script in a temporary directory
// and returns the PowerShell wrapper command plus coordination artifacts (cancelPath, pidPath, exitCodePath, cleanup).
func PrepareWindowsAdminCommandWithArtifacts(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, *WindowsAdminArtifacts, error) {
	settings, err := ResolveWindowsAdminSettings(opts.Env)
	if err != nil {
		return ResolvedCommand{}, nil, err
	}
	requestID, err := newWindowsAdminRequestID()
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
	cancelPath := filepath.Join(tempRoot, requestID+".cancel")
	pidPath := filepath.Join(tempRoot, requestID+".pid")
	notLaunchedPath := filepath.Join(tempRoot, requestID+".not-launched")
	requestPath := ""
	if settings.Mode == windowsAdminScheduledTaskMode && settings.QueueDirectory != "" {
		requestPath = filepath.Join(settings.QueueDirectory, requestID+".pending.json")
	}

	// Windows PowerShell 5.1 reads BOM-less scripts using the system code page.
	launcher := WindowsAdminLauncherScript(cmd, opts.ElevatedEnv, stdoutPath, stderrPath, exitCodePath, cancelPath, pidPath)
	if err := os.WriteFile(launcherPath, append([]byte{0xEF, 0xBB, 0xBF}, []byte(launcher)...), 0o600); err != nil {
		cleanup()
		return ResolvedCommand{}, nil, err
	}

	wrapper, err := WindowsAdminWrapperScript(launcherPath, stdoutPath, stderrPath, exitCodePath, cancelPath, pidPath, notLaunchedPath, requestID, opts.Cwd, settings, opts.Timeout)
	if err != nil {
		cleanup()
		return ResolvedCommand{}, nil, err
	}

	artifacts := &WindowsAdminArtifacts{
		Mode:            settings.Mode,
		RequestID:       requestID,
		TempDir:         tempRoot,
		LauncherPath:    launcherPath,
		StdoutPath:      stdoutPath,
		StderrPath:      stderrPath,
		ExitCodePath:    exitCodePath,
		CancelPath:      cancelPath,
		PIDPath:         pidPath,
		NotLaunchedPath: notLaunchedPath,
		RequestPath:     requestPath,
		CancelGrace:     defaultElevatedCancelGrace,
		Cleanup:         cleanup,
	}
	return ResolvedCommand{
		Executable: "powershell.exe",
		Args:       []string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", wrapper},
	}, artifacts, nil
}

// PrepareWindowsAdminCommand stages the elevated launcher script in a temporary directory
// and returns the PowerShell wrapper command plus a cleanup callback that removes the temp directory.
func PrepareWindowsAdminCommand(cmd ResolvedCommand, opts RunOptions) (ResolvedCommand, func(), error) {
	resolved, artifacts, err := PrepareWindowsAdminCommandWithArtifacts(cmd, opts)
	if err != nil {
		return ResolvedCommand{}, nil, err
	}
	return resolved, artifacts.Cleanup, nil
}

// waitForElevatedCancel waits up to grace for the elevated launcher/broker to affirmatively
// publish a valid numeric exit code at artifacts.ExitCodePath. An early wrapper exit
// (childExitedCh closing) without a valid exit-code file never confirms elevated completion;
// polling continues until a valid exit code appears or grace expires. Once a valid exit code
// is observed, it gives the wrapper a brief drain window to exit cleanly before returning true.
func (pm *ProcessManager) waitForElevatedCancel(artifacts *WindowsAdminArtifacts, childExitedCh <-chan struct{}, grace time.Duration) bool {
	if artifacts == nil || grace <= 0 {
		return false
	}
	waitWrapperDrain := func() {
		select {
		case <-childExitedCh:
			return
		default:
		}
		drainDur := 300 * time.Millisecond
		if grace < drainDur {
			drainDur = grace
		}
		drain := time.NewTimer(drainDur)
		defer drain.Stop()
		select {
		case <-childExitedCh:
		case <-drain.C:
		}
	}
	if artifacts.ConfirmedCompleteOrNeverLaunched() {
		waitWrapperDrain()
		return true
	}
	deadline := time.NewTimer(grace)
	defer deadline.Stop()
	ticker := time.NewTicker(defaultElevatedCancelPoll)
	defer ticker.Stop()
	for {
		select {
		case <-deadline.C:
			return artifacts.ConfirmedCompleteOrNeverLaunched()
		case <-ticker.C:
			if stop := pm.shutdownDeadline.Load(); stop != nil && time.Until(*stop) <= elevatedWrapperStopBudget {
				return artifacts.ConfirmedCompleteOrNeverLaunched()
			}
			if artifacts.ConfirmedCompleteOrNeverLaunched() {
				waitWrapperDrain()
				return true
			}
		}
	}
}
