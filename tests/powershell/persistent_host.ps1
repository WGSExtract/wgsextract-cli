$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
try { [Console]::InputEncoding = $utf8 } catch {}
try { [Console]::OutputEncoding = $utf8 } catch {}
try { [Console]::Out.Flush() } catch {}
try { [Console]::Error.Flush() } catch {}

$protocolIn = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
$protocolOut = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$protocolOut.AutoFlush = $true
$protocolErr = New-Object System.IO.StreamWriter([Console]::OpenStandardError(), $utf8)
$protocolErr.AutoFlush = $true

if (-not ('WgsePersistentHost' -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Globalization;
using System.Management.Automation;
using System.Management.Automation.Host;
using System.Security;
using System.Text;

public sealed class WgsePersistentRawUI : PSHostRawUserInterface {
    public override ConsoleColor BackgroundColor { get; set; }
    public override Size BufferSize { get; set; }
    public override Coordinates CursorPosition { get; set; }
    public override int CursorSize { get; set; }
    public override ConsoleColor ForegroundColor { get; set; }
    public override bool KeyAvailable { get { return false; } }
    public override Size MaxPhysicalWindowSize { get { return new Size(120, 40); } }
    public override Size MaxWindowSize { get { return new Size(120, 40); } }
    public override Coordinates WindowPosition { get; set; }
    public override Size WindowSize { get; set; }
    public override string WindowTitle { get; set; }

    public WgsePersistentRawUI() {
        BufferSize = new Size(120, 40);
        WindowSize = new Size(120, 40);
        WindowTitle = "";
    }

    public override void FlushInputBuffer() { }
    public override BufferCell[,] GetBufferContents(Rectangle rectangle) { return new BufferCell[0, 0]; }
    public override KeyInfo ReadKey(ReadKeyOptions options) { return new KeyInfo(); }
    public override void ScrollBufferContents(Rectangle source, Coordinates destination, Rectangle clip, BufferCell fill) { }
    public override void SetBufferContents(Coordinates origin, BufferCell[,] contents) { }
    public override void SetBufferContents(Rectangle rectangle, BufferCell fill) { }
}

public sealed class WgsePersistentHostUI : PSHostUserInterface {
    private readonly object _sync = new object();
    private readonly StringBuilder _out = new StringBuilder();
    private readonly StringBuilder _err = new StringBuilder();
    private readonly WgsePersistentRawUI _raw = new WgsePersistentRawUI();

    public override PSHostRawUserInterface RawUI { get { return _raw; } }
    public override string ReadLine() { return null; }
    public override SecureString ReadLineAsSecureString() { return new SecureString(); }

    public override void Write(string value) {
        if (value == null) { return; }
        lock (_sync) { _out.Append(value); }
    }

    public override void Write(ConsoleColor foregroundColor, ConsoleColor backgroundColor, string value) {
        Write(value);
    }

    public override void WriteLine() {
        lock (_sync) { _out.Append('\n'); }
    }

    public override void WriteLine(string value) {
        lock (_sync) {
            if (value != null) { _out.Append(value); }
            _out.Append('\n');
        }
    }

    public override void WriteLine(ConsoleColor foregroundColor, ConsoleColor backgroundColor, string value) {
        WriteLine(value);
    }

    public override void WriteErrorLine(string value) {
        lock (_sync) {
            if (value != null) { _err.Append(value); }
            _err.Append('\n');
        }
    }

    public override void WriteDebugLine(string message) { }
    public override void WriteProgress(long sourceId, ProgressRecord record) { }
    public override void WriteVerboseLine(string message) { }

    public override void WriteWarningLine(string message) {
        lock (_sync) {
            _out.Append("WARNING: ");
            if (message != null) { _out.Append(message); }
            _out.Append('\n');
        }
    }

    public override Dictionary<string, PSObject> Prompt(string caption, string message, Collection<FieldDescription> descriptions) {
        return new Dictionary<string, PSObject>();
    }

    public override PSCredential PromptForCredential(string caption, string message, string userName, string targetName) {
        return null;
    }

    public override PSCredential PromptForCredential(string caption, string message, string userName, string targetName, PSCredentialTypes allowedCredentialTypes, PSCredentialUIOptions options) {
        return null;
    }

    public override int PromptForChoice(string caption, string message, Collection<ChoiceDescription> choices, int defaultChoice) {
        return defaultChoice;
    }

    public string TakeOut() {
        lock (_sync) {
            string text = _out.ToString().Replace("\r\n", "\n");
            _out.Length = 0;
            return text;
        }
    }

    public string TakeErr() {
        lock (_sync) {
            string text = _err.ToString().Replace("\r\n", "\n");
            _err.Length = 0;
            return text;
        }
    }

    public void Clear() {
        lock (_sync) {
            _out.Length = 0;
            _err.Length = 0;
        }
    }
}

public sealed class WgsePersistentHost : PSHost {
    private readonly Guid _id = Guid.NewGuid();
    public readonly WgsePersistentHostUI HostUI = new WgsePersistentHostUI();
    public bool ExitRequested;
    public int ExitCode;

    public override CultureInfo CurrentCulture { get { return CultureInfo.CurrentCulture; } }
    public override CultureInfo CurrentUICulture { get { return CultureInfo.CurrentUICulture; } }
    public override Guid InstanceId { get { return _id; } }
    public override string Name { get { return "WgsePersistentHost"; } }
    public override PSHostUserInterface UI { get { return HostUI; } }
    public override Version Version { get { return new Version(1, 0); } }

    public override void EnterNestedPrompt() { }
    public override void ExitNestedPrompt() { }
    public override void NotifyBeginApplication() { }
    public override void NotifyEndApplication() { }

    public override void SetShouldExit(int exitCode) {
        ExitRequested = true;
        ExitCode = exitCode;
    }

    public void Reset() {
        ExitRequested = false;
        ExitCode = 0;
        HostUI.Clear();
    }
}
"@
}

$isWindowsHost = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
$envComparer = if ($isWindowsHost) {
    [System.StringComparer]::OrdinalIgnoreCase
} else {
    [System.StringComparer]::Ordinal
}

$startupEnv = New-Object 'System.Collections.Generic.Dictionary[string,string]' ($envComparer)
foreach ($entry in [Environment]::GetEnvironmentVariables('Process').GetEnumerator()) {
    $startupEnv[[string]$entry.Key] = [string]$entry.Value
}
$hostAddedEnv = New-Object 'System.Collections.Generic.Dictionary[string,string]' ($envComparer)
$spawnPsModulePath = $null
$defaultLocation = [Environment]::CurrentDirectory
$scriptCache = @{}
$wgseHost = New-Object WgsePersistentHost

$commonParams = @{
    'Verbose'               = $true
    'Debug'                 = $true
    'ErrorAction'           = $false
    'WarningAction'         = $false
    'InformationAction'     = $false
    'ProgressAction'        = $false
    'ErrorVariable'         = $false
    'WarningVariable'       = $false
    'InformationVariable'   = $false
    'OutVariable'           = $false
    'OutBuffer'             = $false
    'PipelineVariable'      = $false
}

function Convert-ToStringLine($Item) {
    if ($null -eq $Item) { return '' }
    if ($Item -is [System.Management.Automation.HostInformationMessage]) {
        return [string]$Item.Message
    }
    if ($Item -is [string]) { return $Item }
    return (($Item | Out-String -Width 4096) -replace "(\r?\n)+$", '')
}

function Sync-ProcessEnvironment($DesiredEnv) {
    $currentEnv = New-Object 'System.Collections.Generic.Dictionary[string,string]' ($envComparer)
    foreach ($entry in [Environment]::GetEnvironmentVariables('Process').GetEnumerator()) {
        $currentEnv[[string]$entry.Key] = [string]$entry.Value
    }
    foreach ($kv in $currentEnv.GetEnumerator()) {
        if (-not $DesiredEnv.ContainsKey($kv.Key)) {
            [Environment]::SetEnvironmentVariable($kv.Key, [NullString]::Value, 'Process')
        }
    }
    foreach ($kv in $DesiredEnv.GetEnumerator()) {
        $existing = $null
        if (-not $currentEnv.TryGetValue($kv.Key, [ref]$existing) -or $existing -cne $kv.Value) {
            [Environment]::SetEnvironmentVariable($kv.Key, $kv.Value, 'Process')
        }
    }
}

function Get-ParsedScriptInfo([string]$ScriptPath) {
    $fileInfo = Get-Item -LiteralPath $ScriptPath -ErrorAction Stop
    $cacheKey = "$($fileInfo.FullName)|$($fileInfo.LastWriteTimeUtc.Ticks)|$($fileInfo.Length)"
    if ($scriptCache.ContainsKey($cacheKey)) {
        return $scriptCache[$cacheKey]
    }
    $tokens = $null
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($fileInfo.FullName, [ref]$tokens, [ref]$parseErrors)
    if ($null -ne $parseErrors -and $parseErrors.Count -gt 0) {
        return @{
            ParseErrors = @($parseErrors | ForEach-Object { [string]$_.Message })
        }
    }
    $paramTable = New-Object 'System.Collections.Generic.Dictionary[string,hashtable]' ([System.StringComparer]::OrdinalIgnoreCase)
    $hasCmdletBinding = $false
    if ($null -ne $ast.ParamBlock) {
        foreach ($attr in $ast.ParamBlock.Attributes) {
            $attrName = $attr.TypeName.Name
            if ($attrName -ieq 'CmdletBinding' -or $attrName -ieq 'System.Management.Automation.CmdletBindingAttribute') {
                $hasCmdletBinding = $true
            }
        }
        foreach ($paramAst in $ast.ParamBlock.Parameters) {
            $canonical = $paramAst.Name.VariablePath.UserPath
            $isSwitch = $false
            $aliases = New-Object 'System.Collections.Generic.List[string]'
            foreach ($attr in $paramAst.Attributes) {
                if ($attr -is [System.Management.Automation.Language.TypeConstraintAst]) {
                    $typeName = $attr.TypeName.Name
                    if (
                        $typeName -ieq 'switch' -or
                        $typeName -ieq 'SwitchParameter' -or
                        $typeName -ieq 'System.Management.Automation.SwitchParameter'
                    ) {
                        $isSwitch = $true
                    }
                } elseif ($attr -is [System.Management.Automation.Language.AttributeAst]) {
                    $attrType = $attr.TypeName.Name
                    if ($attrType -ieq 'Alias' -or $attrType -ieq 'System.Management.Automation.AliasAttribute') {
                        foreach ($posArg in $attr.PositionalArguments) {
                            if ($posArg -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
                                [void]$aliases.Add($posArg.Value)
                            }
                        }
                    } elseif ($attrType -ieq 'Parameter' -or $attrType -ieq 'System.Management.Automation.ParameterAttribute') {
                        $hasCmdletBinding = $true
                    }
                }
            }
            $entry = @{ Canonical = $canonical; IsSwitch = $isSwitch }
            $paramTable[$canonical] = $entry
            foreach ($alias in $aliases) {
                if (-not $paramTable.ContainsKey($alias)) {
                    $paramTable[$alias] = $entry
                }
            }
        }
    }
    if ($hasCmdletBinding) {
        foreach ($kv in $commonParams.GetEnumerator()) {
            if (-not $paramTable.ContainsKey($kv.Key)) {
                $paramTable[$kv.Key] = @{ Canonical = $kv.Key; IsSwitch = $kv.Value }
            }
        }
    }
    $info = @{
        ParseErrors = @()
        Ast         = $ast
        Params      = $paramTable
    }
    $scriptCache[$cacheKey] = $info
    return $info
}

function Resolve-ScriptParam($ParamTable, [string]$Name) {
    if ($null -eq $ParamTable -or $ParamTable.Count -eq 0) { return $null }
    $exact = $null
    if ($ParamTable.TryGetValue($Name, [ref]$exact)) {
        return $exact
    }
    $matched = $null
    $matchedCanonical = $null
    foreach ($kv in $ParamTable.GetEnumerator()) {
        if ($kv.Key.StartsWith($Name, [System.StringComparison]::OrdinalIgnoreCase)) {
            if ($null -eq $matched) {
                $matched = $kv.Value
                $matchedCanonical = $kv.Value.Canonical
            } elseif ($kv.Value.Canonical -ine $matchedCanonical) {
                return $null
            }
        }
    }
    return $matched
}

function Parse-SwitchValue([string]$Raw) {
    $trimmed = $Raw.Trim()
    if ($trimmed -ieq '$true' -or $trimmed -ieq 'true' -or $trimmed -ceq '1') { return $true }
    if ($trimmed -ieq '$false' -or $trimmed -ieq 'false' -or $trimmed -ceq '0') { return $false }
    throw "Cannot convert value '$Raw' to type 'System.Management.Automation.SwitchParameter'."
}

function Set-RunspaceHome($Runspace, [string]$TargetHome) {
    if (-not $TargetHome) { return }
    try {
        $Runspace.SessionStateProxy.Provider.GetOne('FileSystem').Home = $TargetHome
    } catch {}
    $currentHome = $Runspace.SessionStateProxy.GetVariable('HOME')
    if ([string]$currentHome -cne $TargetHome) {
        $homeShell = $null
        try {
            $homeShell = [PowerShell]::Create()
            $homeShell.Runspace = $Runspace
            [void]$homeShell.AddScript('param($h) Set-Variable -Name HOME -Value $h -Force -Scope Global').AddArgument($TargetHome)
            [void]$homeShell.Invoke()
        } finally {
            if ($null -ne $homeShell) { $homeShell.Dispose() }
        }
    }
}

while ($true) {
    $line = $protocolIn.ReadLine()
    if ($null -eq $line) { break }
    if (-not $line.Trim()) { continue }

    $req = $line | ConvertFrom-Json
    $reqId = if ($null -ne $req.id) { [string]$req.id } else { '' }
    $scriptPath = [string]$req.script
    $argList = @()
    if ($null -ne $req.args) { $argList = @($req.args) }
    $cwd = if ($req.cwd) { [string]$req.cwd } else { '' }

    if ($null -ne $req.spawn_env_keys) {
        $hostAddedEnv.Clear()
        $spawnKeySet = New-Object 'System.Collections.Generic.HashSet[string]' ($envComparer)
        foreach ($k in $req.spawn_env_keys) {
            [void]$spawnKeySet.Add([string]$k)
        }
        foreach ($kv in $startupEnv.GetEnumerator()) {
            if (-not $spawnKeySet.Contains($kv.Key)) {
                $hostAddedEnv[$kv.Key] = $kv.Value
            }
        }
        $spawnPsModulePath = if ($null -ne $req.spawn_psmodulepath) { [string]$req.spawn_psmodulepath } else { $null }
    }

    $targetHome = $null
    if ($null -ne $req.env) {
        $desiredEnv = New-Object 'System.Collections.Generic.Dictionary[string,string]' ($envComparer)
        foreach ($kv in $hostAddedEnv.GetEnumerator()) {
            $desiredEnv[$kv.Key] = $kv.Value
        }
        foreach ($pair in $req.env) {
            $name = [string]$pair[0]
            if ($null -eq $pair[1]) { continue }
            $val = [string]$pair[1]
            if (
                $name -ieq 'PSModulePath' -and
                $null -ne $spawnPsModulePath -and
                $val -ceq $spawnPsModulePath -and
                $startupEnv.ContainsKey($name)
            ) {
                $desiredEnv[$name] = $startupEnv[$name]
            } else {
                $desiredEnv[$name] = $val
            }
        }
        Sync-ProcessEnvironment $desiredEnv

        if ($isWindowsHost) {
            if ($desiredEnv.ContainsKey('USERPROFILE') -and $desiredEnv['USERPROFILE']) {
                $targetHome = $desiredEnv['USERPROFILE']
            } elseif ($desiredEnv.ContainsKey('HOME') -and $desiredEnv['HOME']) {
                $targetHome = $desiredEnv['HOME']
            }
        } elseif ($desiredEnv.ContainsKey('HOME') -and $desiredEnv['HOME']) {
            $targetHome = $desiredEnv['HOME']
        }
    }

    $savedCwd = [Environment]::CurrentDirectory
    $targetCwd = if ($cwd) { $cwd } else { $defaultLocation }
    $stdoutLines = New-Object 'System.Collections.Generic.List[string]'
    $stderrLines = New-Object 'System.Collections.Generic.List[string]'
    $capturedOutText = ''
    $capturedErrText = ''
    $hostOutText = ''
    $hostErrText = ''
    $exitCode = 0
    $runspace = $null
    $ps = $null

    $origOut = [Console]::Out
    $origErr = [Console]::Error
    $captureOut = New-Object System.IO.StringWriter
    $captureErr = New-Object System.IO.StringWriter
    $syncOut = [System.IO.TextWriter]::Synchronized($captureOut)
    $syncErr = [System.IO.TextWriter]::Synchronized($captureErr)
    $wgseHost.Reset()

    try {
        [Console]::SetOut($syncOut)
        [Console]::SetError($syncErr)
        [Environment]::CurrentDirectory = $targetCwd

        $scriptInfo = $null
        try {
            $scriptInfo = Get-ParsedScriptInfo $scriptPath
        } catch {
            [void]$stderrLines.Add($_.Exception.Message)
            $exitCode = 1
        }

        if ($null -ne $scriptInfo -and $scriptInfo.ParseErrors.Count -gt 0) {
            foreach ($parseErr in $scriptInfo.ParseErrors) {
                [void]$stderrLines.Add($parseErr)
            }
            $exitCode = 1
        } elseif ($null -ne $scriptInfo) {
            $named = @{}
            $positional = New-Object 'System.Collections.Generic.List[object]'
            $argBindError = $null
            $positionalOnly = $false

            try {
                for ($i = 0; $i -lt $argList.Count; $i++) {
                    $arg = [string]$argList[$i]
                    if (-not $positionalOnly -and $arg -ceq '--') {
                        $positionalOnly = $true
                        continue
                    }
                    if (-not $positionalOnly -and $arg.StartsWith('-') -and $arg.Length -gt 1) {
                        $colonIdx = $arg.IndexOf(':')
                        $hasColon = $colonIdx -gt 1
                        $rawName = if ($hasColon) { $arg.Substring(1, $colonIdx - 1) } else { $arg.Substring(1) }
                        $explicitVal = if ($hasColon) { $arg.Substring($colonIdx + 1) } else { '' }
                        $resolved = Resolve-ScriptParam $scriptInfo.Params $rawName
                        if ($null -ne $resolved) {
                            if ($resolved.IsSwitch) {
                                $named[$resolved.Canonical] = if ($hasColon) { Parse-SwitchValue $explicitVal } else { $true }
                                continue
                            }
                            if ($hasColon) {
                                $named[$resolved.Canonical] = $explicitVal
                                continue
                            }
                            if ($i + 1 -lt $argList.Count) {
                                $named[$resolved.Canonical] = [string]$argList[$i + 1]
                                $i++
                                continue
                            }
                            throw "Missing an argument for parameter '$($resolved.Canonical)'."
                        }
                    }
                    [void]$positional.Add($arg)
                }
            } catch {
                $argBindError = $_.Exception.Message
            }

            if ($null -ne $argBindError) {
                [void]$stderrLines.Add($argBindError)
                $exitCode = 1
            } else {
                $runspace = [System.Management.Automation.Runspaces.RunspaceFactory]::CreateRunspace($wgseHost)
                $runspace.Open()
                Set-RunspaceHome $runspace $targetHome
                [void]$runspace.SessionStateProxy.Path.SetLocation($targetCwd)

                $sb = $scriptInfo.Ast.GetScriptBlock()
                $ps = [PowerShell]::Create()
                $ps.Runspace = $runspace
                if ($named.Count -gt 0 -and $positional.Count -gt 0) {
                    [void]$ps.AddScript('param($__wgse_sb, $__wgse_named, $__wgse_pos) & $__wgse_sb @__wgse_named @__wgse_pos', $false)
                    [void]$ps.AddArgument($sb)
                    [void]$ps.AddArgument($named)
                    [void]$ps.AddArgument(@($positional.ToArray()))
                } elseif ($named.Count -gt 0) {
                    [void]$ps.AddScript('param($__wgse_sb, $__wgse_named) & $__wgse_sb @__wgse_named', $false)
                    [void]$ps.AddArgument($sb)
                    [void]$ps.AddArgument($named)
                } elseif ($positional.Count -gt 0) {
                    [void]$ps.AddScript('param($__wgse_sb, $__wgse_pos) & $__wgse_sb @__wgse_pos', $false)
                    [void]$ps.AddArgument($sb)
                    [void]$ps.AddArgument(@($positional.ToArray()))
                } else {
                    [void]$ps.AddScript('param($__wgse_sb) & $__wgse_sb', $false)
                    [void]$ps.AddArgument($sb)
                }

                $threw = $false
                try {
                    $results = $ps.Invoke()
                    foreach ($item in $results) {
                        [void]$stdoutLines.Add((Convert-ToStringLine $item))
                    }
                } catch {
                    $threw = $true
                    $ex = $_.Exception
                    if ($null -ne $ex.InnerException) {
                        [void]$stderrLines.Add($ex.InnerException.Message)
                    } else {
                        [void]$stderrLines.Add($ex.Message)
                    }
                    $exitCode = 1
                }

                foreach ($err in $ps.Streams.Error) {
                    [void]$stderrLines.Add(($err | Out-String -Width 4096).TrimEnd("`r", "`n"))
                }

                if (-not $threw -and $wgseHost.ExitRequested) {
                    $exitCode = [int]$wgseHost.ExitCode
                }
            }
        }
    } finally {
        if ($null -ne $ps) { $ps.Dispose() }
        if ($null -ne $runspace) { $runspace.Dispose() }
        try { [Console]::Out.Flush() } catch {}
        try { [Console]::Error.Flush() } catch {}
        [Console]::SetOut($origOut)
        [Console]::SetError($origErr)
        $capturedOutText = $captureOut.ToString().Replace("`r`n", "`n")
        $capturedErrText = $captureErr.ToString().Replace("`r`n", "`n")
        $captureOut.Dispose()
        $captureErr.Dispose()
        $hostOutText = $wgseHost.HostUI.TakeOut()
        $hostErrText = $wgseHost.HostUI.TakeErr()
        try { [Environment]::CurrentDirectory = $savedCwd } catch {}
    }

    $pipelineOutText = if ($stdoutLines.Count) { ($stdoutLines -join "`n") + "`n" } else { '' }
    $pipelineErrText = if ($stderrLines.Count) { ($stderrLines -join "`n") + "`n" } else { '' }
    $stdoutText = $capturedOutText + $hostOutText + $pipelineOutText
    $stderrText = $capturedErrText + $hostErrText + $pipelineErrText
    $resp = [ordered]@{
        id         = $reqId
        returncode = $exitCode
        stdout     = $stdoutText
        stderr     = $stderrText
    } | ConvertTo-Json -Compress

    $stderrEnd = "__WGSE_PS_STDERR_END_${reqId}__"
    $protocolErr.Write("${stderrEnd}`n")
    $protocolErr.Flush()

    $frameBegin = "__WGSE_PS_FRAME_BEGIN_${reqId}__"
    $frameEnd = "__WGSE_PS_FRAME_END_${reqId}__"
    $protocolOut.Write("${frameBegin}${resp}${frameEnd}`n")
    $protocolOut.Flush()
}
