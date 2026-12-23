param(
    [Parameter(Mandatory=$true)][ValidateSet("samtools", "bcftools")][string]$Tool,
    [Parameter(Mandatory=$true)][string]$Executable,
    [Parameter(Mandatory=$true)][string]$Output
)
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path $Output | Out-Null
$utf8 = [Text.UTF8Encoding]::new($false)
$control = Join-Path $Output "named-output"
$streamed = Join-Path $Output "stdout-output"
if ($Tool -eq "samtools") {
    $sam = Join-Path $Output "input.sam"
    $inputFile = Join-Path $Output "input.bam"
    $record = "read`t0`tchr1`t1`t60`t4M`t*`t0`t0`tACGT`tIIII"
    [IO.File]::WriteAllText($sam, "@HD`tVN:1.6`n@SQ`tSN:chr1`tLN:100`n$record`n", $utf8)
    & $Executable view --no-PG -b -o $inputFile $sam
    if ($LASTEXITCODE) { throw "Could not prepare cat fixture" }
    & $Executable cat --no-PG -o $control $inputFile $inputFile
    if ($LASTEXITCODE) { throw "Named cat output failed" }
    & $Executable cat --no-PG $inputFile $inputFile > $streamed
    if ($LASTEXITCODE) { throw "Redirected cat output failed" }
    $decoded = @(& $Executable view $streamed)
    if ($LASTEXITCODE -or $decoded.Count -ne 2 -or $decoded[0] -cne $record -or $decoded[1] -cne $record) {
        throw "cat changed the alignment records"
    }
    $brokenArgs = @("cat", "--no-PG", "-")
} else {
    $inputFile = Join-Path $Output "input.vcf"
    $headerFile = Join-Path $Output "header.vcf"
    $header = "##fileformat=VCFv4.2`n##contig=<ID=chr1,length=100>`n#CHROM`tPOS`tID`tREF`tALT`tQUAL`tFILTER`tINFO`n"
    $text = $header + "chr1`t1`t.`tA`tC`t.`tPASS`t.`n"
    [IO.File]::WriteAllText($inputFile, $text, $utf8)
    [IO.File]::WriteAllText($headerFile, $header, $utf8)
    & $Executable reheader -h $headerFile -o $control $inputFile
    if ($LASTEXITCODE) { throw "Named reheader output failed" }
    & $Executable reheader -h $headerFile $inputFile > $streamed
    if ($LASTEXITCODE) { throw "Redirected reheader output failed" }
    if ([IO.File]::ReadAllText($streamed) -cne $text) { throw "reheader changed the VCF" }
    $brokenArgs = @("reheader", "-h", $headerFile, "-")
}
if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($control)) -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes($streamed))) {
    throw "Named and redirected output differ"
}
# Close the reader before supplying valid stdin, so output cannot be accepted.
$process = [Diagnostics.Process]::new()
$process.StartInfo.FileName = $Executable
$process.StartInfo.UseShellExecute = $false
$process.StartInfo.RedirectStandardInput = $true
$process.StartInfo.RedirectStandardOutput = $true
$process.StartInfo.RedirectStandardError = $true
foreach ($argument in $brokenArgs) { $process.StartInfo.ArgumentList.Add($argument) }
try {
    if (-not $process.Start()) { throw "Could not start broken-output control" }
    $errors = $process.StandardError.ReadToEndAsync()
    $process.StandardOutput.Close()
    $inputStream = [IO.File]::OpenRead($inputFile)
    try { $inputStream.CopyTo($process.StandardInput.BaseStream) }
    catch [IO.IOException] { }
    finally { $inputStream.Dispose(); $process.StandardInput.Close() }
    if (-not $process.WaitForExit(30000)) {
        $process.Kill($true)
        throw "Broken-output control did not exit"
    }
    $errorText = $errors.GetAwaiter().GetResult()
    if ($Tool -eq "samtools") {
        $reported = $process.ExitCode -eq 1 -and
            ($errorText -split '\r?\n') -ccontains "[bam_cat] Error on closing '-'."
    } else {
        # Process.ExitCode is the signed Windows exit status; bcftools error() exits -1.
        $reported = $process.ExitCode -eq -1 -and $errorText.TrimEnd() -ceq "Failed to write 90 bytes"
    }
    if (-not $reported) {
        throw "Unexpected broken stdout result from $Tool (exit $($process.ExitCode)): $errorText"
    }
    $brokenExit = $process.ExitCode
} finally { $process.Dispose() }
@{tool=$Tool; named_and_stdout_identical=$true; broken_stdout_exit=$brokenExit} |
    ConvertTo-Json | Set-Content (Join-Path $Output result.json)
