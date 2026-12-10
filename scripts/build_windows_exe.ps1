param(
    [string]$OutputDirectory = ""
)

$ErrorActionPreference = "Stop"

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Version = (Get-Content -LiteralPath (Join-Path $Root "VERSION") -Raw).Trim()
if ($Version -notmatch '^\d+\.\d+\.\d+$') {
    throw "VERSION must contain a semantic version such as 0.3.0."
}
if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
    $OutputDirectory = Join-Path $Root "dist\v$Version"
}
elseif (-not [System.IO.Path]::IsPathRooted($OutputDirectory)) {
    $OutputDirectory = Join-Path $Root $OutputDirectory
}
$DistPath = [System.IO.Path]::GetFullPath($OutputDirectory)
$BuildEnvironment = Join-Path ([System.IO.Path]::GetTempPath()) "household-bookkeeping-pyinstaller-$Version"
$BuildPython = Join-Path $BuildEnvironment "Scripts\python.exe"
$ExecutablePath = Join-Path $DistPath "HouseholdBookkeeping-Windows-x64.exe"
$WorkPath = Join-Path ([System.IO.Path]::GetTempPath()) "household-bookkeeping-pyinstaller-work-$Version"
$SpecPath = Join-Path ([System.IO.Path]::GetTempPath()) "household-bookkeeping-pyinstaller-spec-$Version"

if (Test-Path -LiteralPath $DistPath) {
    throw "Refusing to overwrite existing build output: $DistPath"
}
New-Item -ItemType Directory -Path $DistPath | Out-Null

# The user's Windows profile may contain characters that the active console
# code page cannot print. Keep pip/PyInstaller diagnostics UTF-8 safe.
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

if (-not (Test-Path -LiteralPath $BuildPython)) {
    $RepositoryPython = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $RepositoryPython) {
        $PythonForVenv = $RepositoryPython
    }
    else {
        $PythonCommand = Get-Command python -ErrorAction Stop
        $PythonForVenv = $PythonCommand.Source
        & $PythonForVenv -c "import sys; sys.exit(0)" *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "A working Python installation is required to build the Windows app."
        }
    }
    & $PythonForVenv -m venv $BuildEnvironment
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the temporary Python build environment."
    }
}

& $BuildPython -m pip install --disable-pip-version-check --no-color --progress-bar off --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "Could not upgrade pip in the temporary build environment." }
& $BuildPython -m pip install --disable-pip-version-check --no-color --progress-bar off -r (Join-Path $Root "requirements.txt") "pyinstaller>=6.17"
if ($LASTEXITCODE -ne 0) { throw "Could not install the desktop build dependencies." }

$BundledSkill = Join-Path $Root ".agents\skills\household-bookkeeping-software-v0-2\SKILL.md"
if (-not (Test-Path -LiteralPath $BundledSkill)) {
    throw "The public bookkeeping Skill is missing: $BundledSkill"
}

$Arguments = @(
    "--noconfirm"
    "--clean"
    "--onefile"
    "--windowed"
    "--name"
    "HouseholdBookkeeping-Windows-x64"
    "--icon"
    (Join-Path $Root "assets\desktop-mark.ico")
    "--add-data"
    "$(Join-Path $Root 'assets');assets"
    "--add-data"
    "$BundledSkill;.agents/skills/household-bookkeeping-software-v0-2"
    "--collect-all"
    "tkinterdnd2"
    "--collect-all"
    "PIL"
    "--collect-all"
    "tzdata"
    "--distpath"
    $DistPath
    "--workpath"
    $WorkPath
    "--specpath"
    $SpecPath
    (Join-Path $Root "bookkeeping\frozen_entry.py")
)

Push-Location $Root
try {
    & $BuildPython -m PyInstaller @Arguments
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $ExecutablePath)) {
    throw "PyInstaller completed but the executable was not found: $ExecutablePath"
}

Write-Host "Windows app: $ExecutablePath"
