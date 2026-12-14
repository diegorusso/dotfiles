$dotfilesWorkspacePythonVersion = '3.15'

function Find-DotfilesWorkspacePython {
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    $discovery = & uv python find --offline --no-project --system $dotfilesWorkspacePythonVersion 2>&1
    if ($LASTEXITCODE -eq 0) {
        return $discovery | Where-Object { $_ -is [string] } | Select-Object -Last 1
    }
    if (-not ($discovery -match '\(os error 448\)')) { return }

    # RedirectionGuard can block uv's minor-version junctions. Look up installed patch versions directly.
    $installRoot = & uv python dir
    if ($LASTEXITCODE -ne 0 -or -not $installRoot) { return }
    $patchPattern = '^cpython-(' + [regex]::Escape($dotfilesWorkspacePythonVersion) + '\.\d+)-windows-[^-]+-none$'
    $versions = Get-ChildItem -LiteralPath $installRoot -Directory -Attributes '!ReparsePoint' -ErrorAction SilentlyContinue |
        ForEach-Object { if ($_.Name -match $patchPattern) { [version]$Matches[1] } } |
        Sort-Object -Unique -Descending
    foreach ($version in $versions) {
        $executable = & uv python find --offline --no-project --system --managed-python $version.ToString() 2>$null
        if ($LASTEXITCODE -eq 0 -and $executable) { return [string]$executable }
    }
}
