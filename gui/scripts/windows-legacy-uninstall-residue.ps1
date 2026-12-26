function New-ResidueShortcut {
    param([string]$Path, [string]$Target)

    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $shortcut.TargetPath = $Target
    $shortcut.Save()
}

function Invoke-LegacyUninstallResidue {
    $legacyKey = "HKCU:\Software\guiforcli\$ProductName"
    $otherKey = "HKCU:\Software\guiforcli\WGSExtract Windows WebUI"
    $currentKey = Get-ScopeKey -Scope "CurrentUser" -KeyPath $InstallLocationKeyPath
    $desktop = [Environment]::GetFolderPath("DesktopDirectory", "DoNotVerify")
    if (-not $desktop -or -not (Split-Path -Parent $CurrentUserStartMenuShortcut)) {
        throw "This Windows account has no configured Desktop or Start menu."
    }
    $desktopShortcut = Join-Path $desktop "$ProductName.lnk"
    $otherShortcut = Join-Path $desktop "WGSExtract Windows WebUI.lnk"
    $otherDirectory = "$LegacyCurrentUserInstallDirectory Windows WebUI"
    $otherData = "$AppDataDirectory-other"
    $legacyAppData = Join-Path $env:LOCALAPPDATA "dev.guiforcli.web.embed.wgsextract"
    $settings = Join-Path $AppDataDirectory "settings.json"
    $bundleWorkspace = Join-Path $AppDataDirectory "BundleWorkspaces\wgs-extract"
    $legacyRuntime = Join-Path $bundleWorkspace "runtime\wgsextract-cli"
    $target = Join-Path $InstallDirectory "wgsextract-gui.exe"
    $notes = Join-Path $InstallDirectory "app\dist\qualification-user-notes.txt"
    $workspaceMarker = Join-Path $WorkspaceDirectory ".users-workspace"
    $workspaceMarkerText = "WGS Extract users workspace`n"
    $marker = "Keep this qualification fixture.`n"
    $preserved = @(
        (Join-Path $WorkspaceDirectory "My Genomes\fixture.txt"),
        (Join-Path $otherDirectory "fixture.txt"),
        (Join-Path $otherData "fixture.txt"),
        $notes
    )
    $settingsText = @{ usersWorkspaces = @{ "wgs-extract" = $WorkspaceDirectory } } | ConvertTo-Json -Compress

    Invoke-Stage -Name "seed-legacy-uninstall-residue" -ScriptBlock {
        # Refuse to overwrite any existing installs or data. In this mode there is no harness cleanup.
        Assert-NotExists -Paths @(
            $InstallDirectory, $LegacyCurrentUserInstallDirectory, $AppDataDirectory, $legacyAppData, $otherDirectory,
            $otherData, $WorkspaceDirectory, $legacyKey, $otherKey, $currentKey, (Get-UninstallKey -Scope "CurrentUser"),
            $CurrentUserStartMenuShortcut, $desktopShortcut, $otherShortcut
        )
        New-Item -ItemType Directory -Path $LegacyCurrentUserInstallDirectory | Out-Null
        foreach ($path in @($legacyKey, $otherKey)) {
            $location = if ($path -eq $legacyKey) { $LegacyCurrentUserInstallDirectory } else { $otherDirectory }
            New-Item -Path $path -Value $location -Force | Out-Null
        }
        foreach ($runtimeRoot in @($legacyRuntime, $Runtime)) {
            foreach ($part in @("app\.pixi", "bin", "tmp")) {
                New-Item -ItemType Directory -Force -Path (Join-Path $runtimeRoot $part) | Out-Null
            }
            # The uninstall steps remove an app folder only when it has the CLI's installer and Pixi project,
            # as Setup's checkout does; anything else is kept as unknown.
            foreach ($name in @("app\.pixi\config.toml", "app\pixi.toml", "app\install_windows.bat")) {
                Write-Utf8File -LiteralPath (Join-Path $runtimeRoot $name) -Value "# qualification runtime"
            }
        }
        Write-Utf8File -LiteralPath (Join-Path $bundleWorkspace ".bundle-workspace") -Value "GUI for CLI bundle workspace`n"
        New-Item -ItemType Directory -Path $legacyAppData | Out-Null
        Write-Utf8File -LiteralPath (Join-Path $legacyAppData "settings.json") -Value $settingsText
        foreach ($file in $preserved) {
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $file) | Out-Null
            Write-Utf8File -LiteralPath $file -Value $marker
        }
        Write-Utf8File -LiteralPath $workspaceMarker -Value $workspaceMarkerText
        New-ResidueShortcut -Path $desktopShortcut -Target $target
        New-ResidueShortcut -Path $CurrentUserStartMenuShortcut -Target $target
        New-ResidueShortcut -Path $otherShortcut -Target $preserved[1]
        "planted old install folder, runtimes, registry, shortcuts and preservation fixtures"
    }

    Invoke-Stage -Name "install-over-legacy-residue" -ScriptBlock {
        Install-App -Scope "CurrentUser" -Directory $InstallDirectory
        Assert-NotExists -Paths @($legacyKey)
        Assert-Exists -Paths @($Runtime, $legacyRuntime, $legacyAppData, $desktopShortcut, $CurrentUserStartMenuShortcut)
        # Supply the installed bundle's real uninstall steps without launching WebView2 or downloading tools.
        $bundle = Join-Path $InstallDirectory "examples\EmbeddedBundle"
        foreach ($entry in Get-ChildItem -LiteralPath $bundle -Force) {
            Copy-Item -LiteralPath $entry.FullName -Destination $bundleWorkspace -Recurse
        }
        "legacy registration replaced; both runtime layouts still present before uninstall"
    }

    Invoke-Stage -Name "uninstall-and-check-legacy-residue" -ScriptBlock {
        Assert-Exists -Paths @((Join-Path $InstallDirectory "uninstall.exe"))
        # A process still exiting after install can make NSIS fail its running-app
        # check before the hook starts. Never kill it or retry a failed uninstall.
        Wait-WindowsProcessCleanup -GetProcesses {
            Get-CimInstance Win32_Process -Filter "Name = 'wgsextract-gui.exe'" |
                Where-Object { $_.ExecutablePath -eq $target } |
                Select-Object ProcessId, ParentProcessId, Name, @{ Name = "CommandLine"; Expression = { $_.ExecutablePath } }
        } -TimeoutSeconds $ShutdownTimeoutSeconds
        # The uninstaller's hook passes this to wgsextractd, which records what it kept and why.
        $env:WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE = $UninstallSummary
        try {
            Invoke-Uninstaller -Scope "CurrentUser" -Directory $InstallDirectory
        }
        finally {
            Remove-Item Env:WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE -ErrorAction SilentlyContinue
        }
        # A failed uninstall must remain visible; no cleanup runs before or after these assertions.
        Assert-Exists -Paths @($workspaceMarker)
        if ([IO.File]::ReadAllText($workspaceMarker) -cne $workspaceMarkerText) { throw "Users workspace marker changed." }
        $remaining = @(Get-ChildItem -LiteralPath $InstallDirectory -Recurse -File -Force |
            Where-Object { $_.FullName -ne $notes })
        if ($remaining.Count) { throw "Files left by the uninstaller: $($remaining.FullName -join '; ')" }
        Assert-NotExists -Paths @(
            $LegacyCurrentUserInstallDirectory, $bundleWorkspace, $Runtime, $legacyAppData,
            $legacyKey, $currentKey, (Get-UninstallKey -Scope "CurrentUser"),
            $desktopShortcut, $CurrentUserStartMenuShortcut
        )
        Assert-Exists -Paths ($preserved + @($settings, $otherKey, $otherShortcut))
        foreach ($file in $preserved) {
            if ([IO.File]::ReadAllText($file) -cne $marker) { throw "Preserved file changed: $file" }
        }
        if ([IO.File]::ReadAllText($settings) -cne $settingsText) { throw "App settings changed." }
        if ((Get-ItemPropertyValue -LiteralPath $otherKey -Name "(default)") -cne $otherDirectory) {
            throw "The differently named product's registration changed."
        }
        "removed product residue; kept the workspace, settings and unrelated files, registration and shortcut"
    }
}
