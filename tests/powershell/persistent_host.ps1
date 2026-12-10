$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8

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

try {
    while ($true) {
        $line = [Console]::In.ReadLine()
        if ($null -eq $line) { break }
        if (-not $line.Trim()) { continue }

        $req = $line | ConvertFrom-Json
        $scriptPath = [string]$req.script
        $argList = @()
        if ($null -ne $req.args) { $argList = @($req.args) }
        $cwd = if ($req.cwd) { [string]$req.cwd } else { '' }

        $savedEnv = @{}
        $savedCwd = [Environment]::CurrentDirectory
        if ($null -ne $req.env) {
            foreach ($prop in $req.env.PSObject.Properties) {
                $name = $prop.Name
                $savedEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
                $val = if ($null -eq $prop.Value) { $null } else { [string]$prop.Value }
                [Environment]::SetEnvironmentVariable($name, $val, 'Process')
            }
        }

        $stdoutLines = New-Object 'System.Collections.Generic.List[string]'
        $stderrLines = New-Object 'System.Collections.Generic.List[string]'
        $exitCode = 0
        $ps = $null
        try {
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
            try { [void]$runspace.SessionStateProxy.Path.SetLocation($defaultLocation) } catch {}
            [Environment]::CurrentDirectory = $savedCwd
            foreach ($name in $savedEnv.Keys) {
                [Environment]::SetEnvironmentVariable($name, $savedEnv[$name], 'Process')
            }
        }

        $stdoutText = if ($stdoutLines.Count) { ($stdoutLines -join "`n") + "`n" } else { '' }
        $stderrText = if ($stderrLines.Count) { ($stderrLines -join "`n") + "`n" } else { '' }
        $resp = [ordered]@{
            returncode = $exitCode
            stdout = $stdoutText
            stderr = $stderrText
        } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($resp)
        [Console]::Out.Flush()
    }
} finally {
    $runspace.Dispose()
}
