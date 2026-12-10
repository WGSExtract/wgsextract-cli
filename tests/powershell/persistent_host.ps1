$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8

$protocolIn = [Console]::In
$protocolOut = [Console]::Out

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

function Convert-ToStringLine($Item) {
    if ($null -eq $Item) { return '' }
    if ($Item -is [System.Management.Automation.HostInformationMessage]) {
        return [string]$Item.Message
    }
    if ($Item -is [string]) { return $Item }
    return (($Item | Out-String -Width 4096) -replace "(\r?\n)+$", '')
}

$scriptParamCache = @{}
$runspace = [System.Management.Automation.Runspaces.RunspaceFactory]::CreateRunspace()
$runspace.Open()
$defaultLocation = $runspace.SessionStateProxy.Path.CurrentLocation.ProviderPath
$currentRunspaceHome = [string]$runspace.SessionStateProxy.GetVariable('HOME')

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

function Set-RunspaceHome([string]$TargetHome) {
    if (-not $TargetHome -or $TargetHome -ceq $script:currentRunspaceHome) {
        return
    }
    try {
        $runspace.SessionStateProxy.Provider.GetOne('FileSystem').Home = $TargetHome
    } catch {}
    $homeShell = $null
    try {
        $homeShell = [PowerShell]::Create()
        $homeShell.Runspace = $runspace
        [void]$homeShell.AddScript('param($h) Set-Variable -Name HOME -Value $h -Force -Scope Global').AddArgument($TargetHome)
        [void]$homeShell.Invoke()
        $script:currentRunspaceHome = $TargetHome
    } catch {} finally {
        if ($null -ne $homeShell) { $homeShell.Dispose() }
    }
}

try {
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

            $targetHome = $null
            if ($isWindowsHost) {
                if ($desiredEnv.ContainsKey('USERPROFILE') -and $desiredEnv['USERPROFILE']) {
                    $targetHome = $desiredEnv['USERPROFILE']
                } elseif ($desiredEnv.ContainsKey('HOME') -and $desiredEnv['HOME']) {
                    $targetHome = $desiredEnv['HOME']
                }
            } elseif ($desiredEnv.ContainsKey('HOME') -and $desiredEnv['HOME']) {
                $targetHome = $desiredEnv['HOME']
            }
            if ($targetHome) {
                Set-RunspaceHome $targetHome
            }
        }

        $savedCwd = [Environment]::CurrentDirectory
        $stdoutLines = New-Object 'System.Collections.Generic.List[string]'
        $stderrLines = New-Object 'System.Collections.Generic.List[string]'
        $capturedOutText = ''
        $capturedErrText = ''
        $exitCode = 0
        $ps = $null

        $origOut = [Console]::Out
        $origErr = [Console]::Error
        $captureOut = New-Object System.IO.StringWriter
        $captureErr = New-Object System.IO.StringWriter
        $syncOut = [System.IO.TextWriter]::Synchronized($captureOut)
        $syncErr = [System.IO.TextWriter]::Synchronized($captureErr)

        try {
            [Console]::SetOut($syncOut)
            [Console]::SetError($syncErr)

            $meta = $null
            try {
                $fileInfo = Get-Item -LiteralPath $scriptPath -ErrorAction Stop
                $cacheKey = "$($fileInfo.FullName)|$($fileInfo.LastWriteTimeUtc.Ticks)|$($fileInfo.Length)"
                if ($scriptParamCache.ContainsKey($cacheKey)) {
                    $meta = $scriptParamCache[$cacheKey]
                } else {
                    $cmd = Get-Command -Name $scriptPath -ErrorAction Stop
                    $meta = $cmd.Parameters
                    $scriptParamCache[$cacheKey] = $meta
                }
            } catch {
                $meta = $null
            }

            $runspace.SessionStateProxy.SetVariable('LASTEXITCODE', 0)
            [void]$runspace.SessionStateProxy.Path.SetLocation($(if ($cwd) { $cwd } else { $defaultLocation }))

            $ps = [PowerShell]::Create()
            $ps.Runspace = $runspace
            [void]$ps.AddCommand($scriptPath)
            for ($i = 0; $i -lt $argList.Count; $i++) {
                $arg = [string]$argList[$i]
                if ($null -ne $meta -and $arg.StartsWith('-') -and $arg.Length -gt 1) {
                    $paramName = $arg.Substring(1)
                    if ($meta.ContainsKey($paramName)) {
                        if ($meta[$paramName].SwitchParameter) {
                            [void]$ps.AddParameter($paramName, $true)
                            continue
                        }
                        if ($i + 1 -lt $argList.Count) {
                            [void]$ps.AddParameter($paramName, [string]$argList[$i + 1])
                            $i++
                            continue
                        }
                    }
                }
                [void]$ps.AddArgument($arg)
            }

            try {
                $results = $ps.Invoke()
                foreach ($item in $results) {
                    [void]$stdoutLines.Add((Convert-ToStringLine $item))
                }
            } catch {
                $ex = $_.Exception
                if ($null -ne $ex.InnerException) {
                    [void]$stderrLines.Add($ex.InnerException.Message)
                } else {
                    [void]$stderrLines.Add($ex.Message)
                }
                $exitCode = 1
            }

            foreach ($info in $ps.Streams.Information) {
                if ($null -ne $info.MessageData) {
                    [void]$stdoutLines.Add((Convert-ToStringLine $info.MessageData))
                }
            }
            foreach ($err in $ps.Streams.Error) {
                [void]$stderrLines.Add(($err | Out-String -Width 4096).TrimEnd("`r", "`n"))
            }
            $lastCode = $runspace.SessionStateProxy.GetVariable('LASTEXITCODE')
            if ($null -ne $lastCode -and [int]$lastCode -ne 0) {
                $exitCode = [int]$lastCode
            }
        } finally {
            if ($null -ne $ps) { $ps.Dispose() }
            try { [Console]::Out.Flush() } catch {}
            try { [Console]::Error.Flush() } catch {}
            [Console]::SetOut($origOut)
            [Console]::SetError($origErr)
            $capturedOutText = $captureOut.ToString().Replace("`r`n", "`n")
            $capturedErrText = $captureErr.ToString().Replace("`r`n", "`n")
            $captureOut.Dispose()
            $captureErr.Dispose()
            try { [void]$runspace.SessionStateProxy.Path.SetLocation($defaultLocation) } catch {}
            [Environment]::CurrentDirectory = $savedCwd
        }

        $pipelineOutText = if ($stdoutLines.Count) { ($stdoutLines -join "`n") + "`n" } else { '' }
        $pipelineErrText = if ($stderrLines.Count) { ($stderrLines -join "`n") + "`n" } else { '' }
        $stdoutText = $capturedOutText + $pipelineOutText
        $stderrText = $capturedErrText + $pipelineErrText
        $resp = [ordered]@{
            id = $reqId
            returncode = $exitCode
            stdout = $stdoutText
            stderr = $stderrText
        } | ConvertTo-Json -Compress
        $frameBegin = "__WGSE_PS_FRAME_BEGIN_${reqId}__"
        $frameEnd = "__WGSE_PS_FRAME_END_${reqId}__"
        $protocolOut.WriteLine("${frameBegin}${resp}${frameEnd}")
        $protocolOut.Flush()
    }
} finally {
    $runspace.Dispose()
}
