# Physical AI workshop setup - Windows entry point.
#
# Run from a clone of this repository (or double-click install.bat):
#     powershell -ExecutionPolicy Bypass -File install.ps1
# or without cloning, in PowerShell:
#     irm https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.ps1 | iex
#
# Any options are passed on to setup.py, e.g.:  install.ps1 --yes
$ErrorActionPreference = 'Stop'
# When run through "irm ... | iex" there is no script file; "exit" would then close the
# user's PowerShell window, so only exit when running as a file.
$RunningAsFile = [bool]$PSScriptRoot
$RepoRaw = 'https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main'

# Returns @{ Exe = <path>; Args = <array> } for a working Python 3.8+, or $null.
function Find-Python {
    $candidates = @(
        @{ Name = 'py';      Args = @('-3') },
        @{ Name = 'python';  Args = @() },
        @{ Name = 'python3'; Args = @() }
    )
    foreach ($c in $candidates) {
        $cmd = Get-Command $c.Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { continue }
        # Skip the Microsoft Store "python" stub, which only opens the Store.
        if ($cmd.Source -like '*\WindowsApps\*') { continue }
        $testArgs = $c.Args + @('-c', 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)')
        # Windows PowerShell 5.1 can turn native stderr into a terminating error under 'Stop'.
        $ErrorActionPreference = 'Continue'
        & $cmd.Source @testArgs 2>$null
        $ErrorActionPreference = 'Stop'
        if ($LASTEXITCODE -eq 0) { return @{ Exe = $cmd.Source; Args = $c.Args } }
    }
    return $null
}

$python = Find-Python
if (-not $python) {
    Write-Host 'Python 3.8+ was not found.'
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host 'Installing Python 3.12 with winget ...'
        winget install --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
        # Pick up the new PATH without restarting the terminal.
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
        $python = Find-Python
    }
    if (-not $python) {
        Write-Host 'Please install Python from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.'
        if ($RunningAsFile) { exit 1 } else { return }
    }
}

$setup = $null
if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot 'setup.py'))) {
    $setup = Join-Path $PSScriptRoot 'setup.py'
} else {
    $setup = Join-Path ([IO.Path]::GetTempPath()) 'physical-ai-workshop-setup.py'
    Write-Host 'Downloading setup.py ...'
    Invoke-WebRequest -UseBasicParsing "$RepoRaw/setup.py" -OutFile $setup
}

$runArgs = $python.Args + @($setup) + $args
& $python.Exe @runArgs
if ($RunningAsFile) { exit $LASTEXITCODE }
