#requires -Version 7.0
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { throw 'Run this check on native Windows.' }
$repo = Split-Path -LiteralPath $PSScriptRoot

function Assert([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

foreach ($file in @(Join-Path $repo 'bootstrap.ps1') + @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.ps1' -Recurse | Select-Object -ExpandProperty FullName)) {
    $tokens = $null
    $errors = $null
    [Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors) | Out-Null
    Assert ($errors.Count -eq 0) "PowerShell syntax error in $file`: $errors"
}
$terminal = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'terminal.json') -Raw | ConvertFrom-Json
Assert ($terminal.profiles[0].commandline -eq 'pwsh.exe -NoLogo') 'Terminal must launch native PowerShell.'
Write-Output 'PASS PowerShell syntax and Terminal JSON'

$scratch = Join-Path ([IO.Path]::GetTempPath()) ('dotfiles-windows-test-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($scratch) | Out-Null
$previousXdg = $env:XDG_CONFIG_HOME
$previousAppName = $env:NVIM_APPNAME
$previousPath = $env:PATH
try {
    $env:XDG_CONFIG_HOME = $null
    $env:NVIM_APPNAME = $null
    $user = Join-Path $scratch 'user with spaces'
    $appData = Join-Path $user 'AppData/Local'
    $profileFile = Join-Path $scratch 'redirected documents/PowerShell/profile.ps1'
    $arguments = @{ UserHome = $user; LocalAppData = $appData; ProfilePath = $profileFile }
    $bootstrap = Join-Path $repo 'bootstrap.ps1'
    & $bootstrap @arguments | Out-Null
    Assert (-not (Test-Path -LiteralPath $user)) 'Preview created the user directory.'
    Assert (-not (Test-Path -LiteralPath $profileFile)) 'Preview created a profile.'
    if (Get-Command git -ErrorAction SilentlyContinue) {
        $diff = @(& $bootstrap @arguments -Diff)
        Assert (@($diff | Where-Object { $_ -like '*init.lua*' }).Count -gt 0) 'New Neovim tree was absent from the diff.'
        Assert (-not (Test-Path -LiteralPath $user)) 'Diff preview created the user directory.'
    }
    [IO.Directory]::CreateDirectory((Join-Path $user '.config/git')) | Out-Null
    [IO.Directory]::CreateDirectory((Split-Path -LiteralPath $profileFile)) | Out-Null
    [IO.File]::WriteAllText((Join-Path $user '.gitconfig'), 'original git config')
    $gitIdentityFile = Join-Path $user '.config/git/identity.gitconfig'
    $gitIdentity = "[user]`n    email = work@example.test`n"
    [IO.File]::WriteAllText($gitIdentityFile, $gitIdentity)
    [IO.File]::WriteAllText($profileFile, 'original redirected profile')
    [IO.File]::WriteAllText((Join-Path $user '.config/extra.ps1'), '$env:DOTFILES_TEST_EXTRA = "local"')
    [IO.File]::WriteAllText((Join-Path $user '.config/extra'), 'local bash override')
    & $bootstrap @arguments -Apply | Out-Null
    $backupParent = Join-Path $appData 'dotfiles/backups'
    $backups = @(Get-ChildItem -LiteralPath $backupParent -Directory)
    Assert ($backups.Count -eq 1) 'Expected one install backup.'
    $backup = $backups[0].FullName
    Assert ([IO.File]::ReadAllText((Join-Path $user '.gitconfig')) -eq [IO.File]::ReadAllText((Join-Path $repo '.gitconfig'))) 'Git config was not installed.'
    if (Get-Command git -ErrorAction SilentlyContinue) {
        $email = git config --file (Join-Path $user '.gitconfig') --includes --get user.email
        Assert ($LASTEXITCODE -eq 0 -and $email -eq 'work@example.test') 'Machine Git identity did not override the shared default.'
    }
    Assert (Test-Path -LiteralPath (Join-Path $appData 'nvim/init.lua')) 'Neovim configuration missing.'
    Assert (Test-Path -LiteralPath (Join-Path $user '.psmux.conf')) 'Native multiplexer configuration missing.'
    Assert (Test-Path -LiteralPath (Join-Path $user '.tmux/layouts/workspace.py')) 'Shared workspace helper missing.'
    Assert (Test-Path -LiteralPath (Join-Path $user '.config/dotfiles/windows/workspace/python.ps1')) 'Native workspace Python resolver missing.'
    Assert (Test-Path -LiteralPath (Join-Path $user '.config/dotfiles/windows/workspace/native-agents.py')) 'Native agent helper missing.'
    $zellijConfig = Join-Path $user 'AppData/Roaming/Zellij/config'
    Assert (Test-Path -LiteralPath (Join-Path $zellijConfig 'layouts/repo.kdl')) 'Native Zellij layout missing.'
    $nativeConfig = Get-Content -LiteralPath (Join-Path $zellijConfig 'config.kdl') -Raw
    Assert ($nativeConfig.Contains('session_serialization true')) 'Zellij persistence was not enabled.'
    Assert (-not $nativeConfig.Contains('Run "bash"')) 'Native Zellij configuration still launches Bash.'
    Assert ((Get-Content -LiteralPath (Join-Path $zellijConfig 'layouts/repo.kdl') -Raw).Contains('"-NoExit"')) 'Workspace commands do not return to PowerShell.'
    Assert (Test-Path -LiteralPath (Join-Path $appData 'Microsoft/Windows Terminal/Fragments/dotfiles/terminal.json')) 'Terminal fragment missing.'
    Assert ([IO.File]::ReadAllText((Join-Path $user '.config/extra')) -eq 'local bash override') 'Bash override changed.'
    Assert ([IO.File]::ReadAllText((Join-Path $user '.config/extra.ps1')) -eq '$env:DOTFILES_TEST_EXTRA = "local"') 'PowerShell override changed.'
    & $bootstrap @arguments -Apply | Out-Null
    Assert (@(Get-ChildItem -LiteralPath $backupParent -Directory).Count -eq 1) 'Repeated apply created a backup.'
    & $bootstrap @arguments -Restore $backup | Out-Null
    Assert ([IO.File]::ReadAllText($profileFile) -ne 'original redirected profile') 'Restore preview changed the profile.'
    & $bootstrap @arguments -Restore $backup -Apply | Out-Null
    Assert ([IO.File]::ReadAllText($profileFile) -eq 'original redirected profile') 'Redirected profile was not restored.'
    Assert ([IO.File]::ReadAllText((Join-Path $user '.gitconfig')) -eq 'original git config') 'Git config was not restored.'
    Assert ([IO.File]::ReadAllText($gitIdentityFile) -eq $gitIdentity) 'Git identity file changed during apply or restore.'
    Assert (-not (Test-Path -LiteralPath (Join-Path $appData 'nvim'))) 'Restore retained newly installed editor config.'
    Assert (-not (Test-Path -LiteralPath (Join-Path $zellijConfig 'config.kdl'))) 'Restore retained newly installed Zellij config.'
    $safety = @(Get-ChildItem -LiteralPath $backupParent -Directory | Where-Object FullName -ne $backup)[0].FullName
    & $bootstrap @arguments -Restore $safety -Apply | Out-Null
    Assert (Test-Path -LiteralPath (Join-Path $appData 'nvim/init.lua')) 'Undoing a restore failed.'
    Write-Output 'PASS offline preview, install, idempotence, restore, and restore undo'

    $manifestFile = Join-Path $backup 'restore.json'
    $validManifest = [IO.File]::ReadAllText($manifestFile)
    $tampered = $validManifest | ConvertFrom-Json -AsHashtable
    $tampered.Entries[0].Id = '../extra.ps1'
    [IO.File]::WriteAllText($manifestFile, ($tampered | ConvertTo-Json -Depth 8))
    $rejected = $false
    try { & $bootstrap @arguments -Restore $backup -Apply | Out-Null } catch { $rejected = $true }
    Assert $rejected 'Unsafe restore manifest was accepted.'
    [IO.File]::WriteAllText($manifestFile, $validManifest)
    $env:XDG_CONFIG_HOME = Join-Path $scratch 'custom config'
    $preview = @(& $bootstrap @arguments)
    Assert (@($preview | Where-Object { $_ -like 'SKIP*Neovim*' }).Count -eq 1) 'Custom Neovim namespace was not preserved.'
    $env:XDG_CONFIG_HOME = $null

    $linkedUser = Join-Path $scratch 'linked user'
    $outside = Join-Path $scratch 'outside managed paths'
    [IO.Directory]::CreateDirectory($linkedUser) | Out-Null
    [IO.Directory]::CreateDirectory($outside) | Out-Null
    $junction = Join-Path $linkedUser '.config'
    New-Item -ItemType Junction -Path $junction -Target $outside | Out-Null
    $rejected = $false
    try {
        & $bootstrap -UserHome $linkedUser -LocalAppData (Join-Path $linkedUser 'AppData/Local') -ProfilePath (Join-Path $linkedUser 'Documents/PowerShell/profile.ps1') -Apply | Out-Null
    } catch { $rejected = $true }
    Assert $rejected 'Managed directory junction was accepted.'
    Assert (@(Get-ChildItem -LiteralPath $outside -Force).Count -eq 0) 'Installer followed the junction.'
    # Remove the verified junction itself before recursively cleaning the test root.
    Remove-Item -LiteralPath $junction -Force
    Write-Output 'PASS local overrides, custom editor namespace, and restore/path guards'

    $releaseInstaller = Join-Path $PSScriptRoot 'zellij.ps1'
    $releaseRoot = Join-Path $scratch 'official release test'
    & $releaseInstaller -LocalAppData $releaseRoot | Out-Null
    Assert (-not (Test-Path -LiteralPath $releaseRoot)) 'Zellij package preview created files.'
    $unverified = Join-Path $releaseRoot 'dotfiles/bin/zellij.exe'
    [IO.Directory]::CreateDirectory((Split-Path -LiteralPath $unverified)) | Out-Null
    [IO.File]::WriteAllText($unverified, 'unverified existing binary')
    $rejected = $false
    try { & $releaseInstaller -LocalAppData $releaseRoot -Apply | Out-Null } catch { $rejected = $_.Exception.Message -like '*different executable*' }
    Assert $rejected 'Official installer accepted an unverified namesake executable.'
    Assert ([IO.File]::ReadAllText($unverified) -eq 'unverified existing binary') 'Official installer replaced an existing executable.'
    Write-Output 'PASS official Zellij offline preview and existing-binary provenance guard'

    & {
        . (Join-Path $PSScriptRoot 'workspace/python.ps1')
        $managed = Join-Path $scratch 'managed Python'
        foreach ($version in '3.13.12', '3.15.3', '3.15.10') {
            [IO.Directory]::CreateDirectory((Join-Path $managed "cpython-$version-windows-aarch64-none")) | Out-Null
        }
        $compatiblePython = Join-Path $managed 'cpython-3.15.3-windows-aarch64-none/python.exe'
        function uv {
            $global:LASTEXITCODE = 0
            switch ($args -join ' ') {
                'python find --offline --no-project --system 3.15' {
                    $global:LASTEXITCODE = 1
                    'Cannot traverse an untrusted mount point (os error 448)'
                }
                'python dir' { $managed }
                'python find --offline --no-project --system --managed-python 3.15.10' { $global:LASTEXITCODE = 1 }
                'python find --offline --no-project --system --managed-python 3.15.3' { $compatiblePython }
                default { throw "Unexpected uv arguments: $args" }
            }
        }
        Assert ((Find-DotfilesWorkspacePython) -eq $compatiblePython) 'Workspace Python did not bypass the blocked junction using an installed 3.15 patch version.'
    }
    Write-Output 'PASS workspace Python 3.15 discovery with a blocked managed junction'

    # These command doubles verify package selection and failure propagation offline.
    $global:DotfilesPackageCalls = [Collections.Generic.List[string]]::new()
    function global:winget {
        $global:DotfilesPackageCalls.Add('winget ' + ($args -join ' '))
        $global:LASTEXITCODE = 0
    }
    function global:tree-sitter {
        $global:DotfilesPackageCalls.Add('tree-sitter ' + ($args -join ' '))
        $global:LASTEXITCODE = 0
        'tree-sitter 0.26.13'
    }
    function global:nvim {
        $global:LASTEXITCODE = 0
        'NVIM v0.12.5'
    }
    function global:uv {
        $global:DotfilesPackageCalls.Add('uv ' + ($args -join ' '))
        $global:LASTEXITCODE = if (($args -join ' ') -like 'python find *') { 1 } else { 0 }
    }
    function global:psmux {
        $global:LASTEXITCODE = 0
        'psmux 3.3.8'
    }
    # Keep release downloads out of this offline package-selection test.
    $packageFixture = Join-Path $scratch 'package workflow'
    [IO.Directory]::CreateDirectory($packageFixture) | Out-Null
    foreach ($name in @('packages.ps1', 'packages.json', 'tree-sitter.ps1', 'psmux-package.ps1')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $packageFixture
    }
    $workspaceFixture = Join-Path $packageFixture 'workspace'
    [IO.Directory]::CreateDirectory($workspaceFixture) | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'workspace/python.ps1') -Destination $workspaceFixture
    [IO.File]::WriteAllText((Join-Path $packageFixture 'zellij.ps1'), 'param([switch]$Apply); if ($Apply) { $global:DotfilesPackageCalls.Add("official-zellij install") }')
    $helper = Join-Path $packageFixture 'packages.ps1'
    & $helper -Profile Work | Out-Null
    Assert ($global:DotfilesPackageCalls.Count -eq 0) 'Package preview invoked an installer.'
    & $helper -Profile Work -Apply | Out-Null
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like '*AgileBits.1Password*' }).Count -eq 1) 'Work profile omitted its applications.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like '*VideoLAN.VLC*' }).Count -eq 0) 'Work profile selected personal applications.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like '*Neovim.Neovim*--version 0.12.*' }).Count -eq 1) 'Neovim version was not selected explicitly.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like '*marlocarlo.psmux*--version 3.3.8*' }).Count -eq 1) 'PSMux version was not selected explicitly.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -eq 'uv python install --no-bin --no-registry 3.15' }).Count -eq 1) 'Workspace Python runtime was not provisioned.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like 'tree-sitter --version' }).Count -eq 1) 'Existing standalone CLI was not detected.'
    Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -eq 'official-zellij install' }).Count -eq 1) 'Official Zellij release installer was omitted.'

    $previousLocalAppData = $env:LOCALAPPDATA
    try {
        $env:LOCALAPPDATA = Join-Path $scratch 'package preflight'
        $muxDirectory = Join-Path $env:LOCALAPPDATA 'Microsoft/WinGet/Packages/marlocarlo.psmux_Microsoft.Winget.Source_8wekyb3d8bbwe'
        $global:DotfilesMuxProcessCalls = 0
        $global:DotfilesMuxProcesses = @(
            [pscustomobject]@{ Id = 101; Path = (Join-Path $muxDirectory 'tmux.exe') },
            [pscustomobject]@{ Id = 102; Path = (Join-Path $muxDirectory 'psmux.exe') },
            [pscustomobject]@{ Id = 103; Path = (Join-Path $muxDirectory 'pmux.exe') }
        )
        function Get-Process {
            $global:DotfilesMuxProcessCalls++
            $global:DotfilesMuxProcesses
        }
        $global:DotfilesPackageCalls.Clear()
        & $helper | Out-Null
        Assert ($global:DotfilesMuxProcessCalls -eq 0) 'Preview inspected live multiplexer processes.'
        $failure = $null
        try { & $helper -Apply | Out-Null } catch { $failure = $_.Exception.Message }
        Assert ($failure -like '*PSMux upgrade*blocked*PID 101, 102, 103*tmux kill-server*') "Locked or partially removed PSMux did not give recovery instructions: $failure"
        Assert ($global:DotfilesPackageCalls.Count -eq 0) 'An installer ran before the locked-package preflight.'

        . (Join-Path $PSScriptRoot 'psmux-package.ps1')
        $global:DotfilesMuxVersion = [version]'3.3.4'
        function Get-PsmuxPackageVersion { $global:DotfilesMuxVersion }
        $rejected = $false
        try { Assert-PsmuxPackageUnlocked -RequiredVersion '3.3.8' } catch { $rejected = $true }
        Assert $rejected 'A locked older multiplexer was allowed to upgrade.'
        $global:DotfilesMuxVersion = [version]'3.3.8'
        Assert-PsmuxPackageUnlocked -RequiredVersion '3.3.8'
        $global:DotfilesMuxVersion = [version]'3.3.4'
        $global:DotfilesMuxProcesses = @([pscustomobject]@{ Id = 104; Path = (Join-Path $scratch 'portable/tmux.exe') })
        Assert-PsmuxPackageUnlocked -RequiredVersion '3.3.8'
        Write-Output 'PASS PSMux upgrade locks, partial-install recovery, offline preview, and unaffected installations'
    } finally {
        $env:LOCALAPPDATA = $previousLocalAppData
        Remove-Item Function:\Get-Process, Function:\Get-PsmuxPackageVersion, Function:\Assert-PsmuxPackageUnlocked -ErrorAction SilentlyContinue
        Remove-Variable DotfilesMuxProcessCalls, DotfilesMuxProcesses, DotfilesMuxVersion -Scope Global -ErrorAction SilentlyContinue
    }
    foreach ($skipCode in @(-1978335135, -1978335189)) {
        $global:DotfilesWingetSkipCode = $skipCode
        $global:DotfilesPackageCalls.Clear()
        function global:winget {
            $global:DotfilesPackageCalls.Add('winget ' + ($args -join ' '))
            $global:LASTEXITCODE = $global:DotfilesWingetSkipCode
        }
        $result = @(& $helper -Apply)
        Assert (@($result | Where-Object { $_ -eq 'UNCHANGED Microsoft.PowerShell' }).Count -eq 1) "Existing PowerShell was not skipped for exit $skipCode."
        Assert (@($global:DotfilesPackageCalls | Where-Object { $_ -like 'winget *zig.zig*' }).Count -eq 1) "Package installation did not continue after exit $skipCode."
    }
    . (Join-Path $PSScriptRoot 'interactive.ps1')
    Assert ($env:EDITOR -eq 'nvim') 'PowerShell did not select Neovim.'
    Assert ($env:STARSHIP_CONFIG -eq (Join-Path $HOME '.config/starship.toml')) 'PowerShell did not select the shared prompt.'
    $previousColour = $env:DOTFILES_COLOUR
    $global:DotfilesZellijCalls = [Collections.Generic.List[object]]::new()
    function global:zellij { $global:DotfilesZellijCalls.Add(@($args)) }
    try {
        $env:DOTFILES_COLOUR = 'unknown'
        zj
        $launch = $global:DotfilesZellijCalls[-1]
        Assert (($launch -join ' ') -like "attach --create --force-run-commands $([Environment]::MachineName) options --theme dotfiles-green*") 'Machine session or fallback theme incorrect.'
        foreach ($accent in 'orange', 'raspberry') {
            $env:DOTFILES_COLOUR = $accent
            zj
            Assert (($global:DotfilesZellijCalls[-1] -join ' ') -like "* options --theme dotfiles-$accent *") "Wrong Zellij theme for $accent."
        }
        $env:DOTFILES_COLOUR = 'PURPLE'
        zj --session test-explicit
        Assert (($global:DotfilesZellijCalls[-1] -join ' ') -like '--session test-explicit options --theme dotfiles-purple*') 'Explicit Zellij arguments or theme were lost.'
        zj --version
        Assert (($global:DotfilesZellijCalls[-1] -join ' ') -eq '--version') 'Non-launch Zellij arguments were changed.'
        zj ls
        Assert (($global:DotfilesZellijCalls[-1] -join ' ') -eq 'ls') 'Native CLI aliases were changed.'
        zj --session run
        Assert (($global:DotfilesZellijCalls[-1] -join ' ') -like '--session run options --theme dotfiles-purple*') 'A session name was mistaken for a CLI command.'
        zj --session test-explicit ac save-session
        Assert (($global:DotfilesZellijCalls[-1] -join ' ') -eq '--session test-explicit ac save-session') 'CLI actions with global arguments were changed.'
    } finally {
        $env:DOTFILES_COLOUR = $previousColour
        Remove-Item Function:\zellij
        Remove-Variable DotfilesZellijCalls -Scope Global
    }
    Write-Output 'PASS Zellij machine launcher, explicit arguments, themes, and CLI passthrough'
    $newDirectory = Join-Path $scratch 'native shell directory'
    $previousLocation = Get-Location
    try {
        mkd $newDirectory
        Assert ((Get-Location).Path -eq $newDirectory) 'mkd did not enter the literal directory.'
    } finally { Set-Location -LiteralPath $previousLocation.Path }
    function global:winget { $global:LASTEXITCODE = 42 }
    $rejected = $false
    try { & $helper -Apply | Out-Null } catch { $rejected = $true }
    Assert $rejected 'Package helper ignored installation failure.'
    Write-Output 'PASS native shell setup, package selection, already-installed results, and failure handling'
} finally {
    $env:XDG_CONFIG_HOME = $previousXdg
    $env:NVIM_APPNAME = $previousAppName
    $env:PATH = $previousPath
    Remove-Item Function:\winget, Function:\tree-sitter, Function:\nvim, Function:\uv, Function:\psmux -ErrorAction SilentlyContinue
    Remove-Variable DotfilesPackageCalls -Scope Global -ErrorAction SilentlyContinue
    Remove-Variable DotfilesWingetSkipCode -Scope Global -ErrorAction SilentlyContinue
    # The generated path must remain an immediate child of the system temp folder.
    $resolved = [IO.Path]::GetFullPath($scratch)
    Assert ((Split-Path -LiteralPath $resolved).TrimEnd('\') -eq [IO.Path]::GetTempPath().TrimEnd('\')) 'Unsafe test cleanup path.'
    if (Test-Path -LiteralPath $resolved) { Remove-Item -LiteralPath $resolved -Recurse -Force }
}
if (Get-Command nvim -CommandType Application -ErrorAction SilentlyContinue) {
    $previousClipboardCheck = $env:DOTFILES_ASTROCORE_CHECK
    try {
        $env:DOTFILES_ASTROCORE_CHECK = Join-Path $repo '.config/nvim/lua/plugins/astrocore.lua'
        & nvim --headless --clean -u NONE -i NONE -l (Join-Path $repo 'tests/nvim-clipboard.lua')
        Assert ($LASTEXITCODE -eq 0) 'Neovim clipboard checks failed.'
    } finally { $env:DOTFILES_ASTROCORE_CHECK = $previousClipboardCheck }
} else {
    Write-Output 'SKIP Neovim clipboard checks (nvim not installed)'
}
Write-Output 'All native Windows checks passed.'
