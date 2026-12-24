$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $env:RECIPE_DIR "..\..\..\..")).Path
$vcpkg = Join-Path $repo "scratch\vcpkg"
$hts = Join-Path $env:SRC_DIR "out\hts"
$build = Join-Path $env:SRC_DIR "out\build"
$common = Join-Path $repo "packaging\windows\recipes\bwa-mem3"
$generator = @("-G", "Visual Studio 18 2026", "-A", "ARM64", "-T", "ClangCL")
$config = "Release\"
if ((Get-Command clang-cl -ErrorAction SilentlyContinue) -and
    (Get-Command ninja -ErrorAction SilentlyContinue) -and
    (Get-Command lld-link -ErrorAction SilentlyContinue)) {
    $generator = @("-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_C_COMPILER=clang-cl",
        "-DCMAKE_CXX_COMPILER=clang-cl", "-DCMAKE_LINKER=lld-link", "-DCMAKE_SYSTEM_PROCESSOR=ARM64")
    $config = ""
    # rattler-build sets LIB, so lld-link doesn't look for the SDK and CRT itself.
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $studio = & $vswhere -latest -products * -property installationPath `
        -requires Microsoft.VisualStudio.Component.VC.Tools.ARM64
    if (-not $studio) { throw "Visual Studio's ARM64 C++ tools are required" }
    $settings = & cmd.exe /d /c "`"$studio\VC\Auxiliary\Build\vcvarsarm64.bat`" >nul && set"
    if ($LASTEXITCODE) { throw "Visual Studio environment setup failed" }
    foreach ($setting in $settings) {
        $name, $value = $setting -split "=", 2
        if ($name -in "INCLUDE", "LIB", "LIBPATH") { Set-Item "env:$name" $value }
        if ($name -eq "WindowsSdkVerBinPath") { $sdk = $value.Replace("\", "/").TrimEnd("/") + "/arm64" }
        if ($name -eq "VCToolsInstallDir") { $msvc = $value.Replace("\", "/").TrimEnd("/") }
    }
    # LLVM packages differ in which of llvm-lib, llvm-rc and llvm-mt they include.
    $generator += "-DCMAKE_AR=$msvc/bin/Hostarm64/arm64/lib.exe", "-DCMAKE_RC_COMPILER=$sdk/rc.exe",
        "-DCMAKE_MT=$sdk/mt.exe"
}
& cmake -S "$repo\packaging\windows-arm64\recipes\htslib" -B $hts @generator `
    "-DCMAKE_TOOLCHAIN_FILE=$vcpkg\scripts\buildsystems\vcpkg.cmake" `
    "-DVCPKG_TARGET_TRIPLET=arm64-windows-static" "-DWGSE_HTS_VERSION=1.24" `
    "-DWGSE_HTSLIB_SOURCE=$env:SRC_DIR\hts" "-DWGSE_HTSLIB_TOOLS=OFF"
if ($LASTEXITCODE) { throw "HTSlib configure failed" }
& cmake --build $hts --config Release --target hts --parallel 2
if ($LASTEXITCODE) { throw "HTSlib compile failed" }
& cmake -S $common -B $build @generator "-DWGSE_SOURCE=$env:SRC_DIR" `
    "-DWGSE_HTS_BUILD:PATH=$hts" "-DWGSE_HTS_LIB:FILEPATH=$hts\${config}hts.lib"
if ($LASTEXITCODE) { throw "bwa-mem3 configure failed" }
& cmake --build $build --config Release --parallel 2
if ($LASTEXITCODE) { throw "bwa-mem3 compile failed" }
& python "$common\qualify.py" "$build\$config" "$env:PREFIX\Library\bin" "$env:SRC_DIR\out\gates" arm64
if ($LASTEXITCODE) { throw "bwa-mem3 ARM64 qualification failed" }
& "$repo\scripts\audit_windows_arm64.ps1" -Prefix $env:PREFIX -Report "$env:SRC_DIR\out\pe.json"
$licenses = Join-Path $env:PREFIX "Library\share\wgse-bwa-mem3\licenses"
New-Item -ItemType Directory -Force -Path $licenses | Out-Null
foreach ($dependency in @("zlib", "pthreads", "getopt-win32", "libdeflate", "bzip2", "liblzma", "tre")) {
    Copy-Item "$hts\vcpkg_installed\arm64-windows-static\share\$dependency\copyright" `
        (Join-Path $licenses "$dependency.txt")
}
