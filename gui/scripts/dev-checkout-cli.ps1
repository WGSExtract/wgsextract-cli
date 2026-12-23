# Serves the Web UI in dev mode (TypeScript watch, server restart, browser
# reload) with the WGSExtract bundle running the CLI from this checkout, so a
# browser refresh picks up both GUI and CLI edits.
#   powershell -ExecutionPolicy Bypass -File gui\scripts\dev-checkout-cli.ps1 [-Port 8787]
param([int]$Port = 8787)
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not (Test-Path -LiteralPath (Join-Path $repo ".pixi\envs\default\conda-meta\pixi") -PathType Leaf)) {
    throw "This checkout's Pixi environment is not installed. Run 'pixi install' in $repo first."
}

# The bundle's Windows runner wants a setup-shaped runtime: <runtime>\app (the
# checkout, through a junction) and the <runtime>\bin\wgsextract.cmd shim setup
# writes. Keep it out of the repository and the installed app's data folder.
$runtime = Join-Path $env:LOCALAPPDATA ("wgsextract-gui-dev\cli-dev\" + (Split-Path -Leaf $repo))
$app = Join-Path $runtime "app"
$bin = Join-Path $runtime "bin"
New-Item -ItemType Directory -Force $bin | Out-Null
$existing = Get-Item -LiteralPath $app -Force -ErrorAction SilentlyContinue
if ($existing -and $existing.LinkType -ne "Junction") {
    throw "$app exists and is not a junction; remove it and rerun."
}
if ($existing -and [string]$existing.Target -ne $repo) {
    # Removes only the junction, never the checkout it points to.
    $existing.Delete()
    $existing = $null
}
if (-not $existing) {
    New-Item -ItemType Junction -Path $app -Target $repo | Out-Null
}
Set-Content -Encoding ascii -LiteralPath (Join-Path $bin "wgsextract.cmd") -Value @(
    "@echo off",
    "pixi run --no-install --frozen --environment default --manifest-path `"%~dp0..\app\pixi.toml`" wgsextract %*"
)

# As setup does, save Pixi's activation so the runner starts the CLI with the
# environment's Python instead of `pixi run` for every page's data source.
# Without it, commands still run, through Pixi.
$activation = Join-Path $repo ".pixi\wgsextract-activation.json"
Remove-Item -LiteralPath $activation -ErrorAction SilentlyContinue
$installedCli = Join-Path $repo "gui\examples\WGSExtract\scripts\installed_cli.py"
$python = Join-Path $repo ".pixi\envs\default\python.exe"
$previousOutputEncoding = $OutputEncoding
$previousConsoleEncoding = [Console]::OutputEncoding
Push-Location $repo
try {
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = $OutputEncoding
    $hook = & pixi shell-hook --json --frozen --environment default | Out-String
    if ($LASTEXITCODE -ne 0) { throw "pixi shell-hook failed" }
    $hook | & $python -X utf8 $installedCli capture $activation
    if ($LASTEXITCODE -ne 0) { throw "could not save it" }
} catch {
    Write-Warning "Could not cache the CLI's activation; commands will run through Pixi. $_"
} finally {
    Pop-Location
    [Console]::OutputEncoding = $previousConsoleEncoding
    $OutputEncoding = $previousOutputEncoding
}
# An agent's shell can set this; then every data source compiles the CLI's
# modules again, a second or more on Windows.
Remove-Item Env:PYTHONDONTWRITEBYTECODE -ErrorAction SilentlyContinue

$env:WGSEXTRACT_APP_DIR = $app
Write-Host "CLI: $repo (via $app)"
Set-Location (Join-Path $repo "gui\app")
& npm run dev -- --bundle ..\examples\WGSExtract --port $Port
exit $LASTEXITCODE
