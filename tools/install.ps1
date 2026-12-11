# Edge GEX Lab installer, run by install.bat (and setup.bat). Every step is safe to repeat: finished steps are
# skipped. It installs Python (and Node.js only when the web page is not prebuilt) with winget after asking,
# creates the Python environment, creates .env for your keys and puts an "Edge GEX Lab" shortcut on the desktop.
#   -Yes          install missing tools without asking
#   -NoShortcut   no desktop shortcut (or set GEXLAB_NO_SHORTCUT=1)
param([switch]$Yes, [switch]$NoShortcut)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Step([int]$n, [string]$text) { Write-Host "[$n/5] $text" -ForegroundColor Green }
function Note([string]$text) { Write-Host "      $text" }
function Fail([string]$text) { Write-Host ""; Write-Host $text -ForegroundColor Yellow; exit 1 }

function Ask([string]$question) {
    if ($Yes) { return $true }
    $a = Read-Host "      $question [Y/n]"
    return ($a -eq "" -or $a -match "^(y|yes)$")
}

# Reload PATH from the registry, so a tool winget just installed is found without opening a new window.
function Update-PathFromRegistry {
    $m = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $u = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = (@($m, $u) | Where-Object { $_ }) -join ";"
}

# The full path of a Python 3.11 or newer, or $null. The Microsoft Store "python" alias prints a message instead
# of a path, so only an existing file counts.
function Find-Python {
    $ErrorActionPreference = "Continue"   # a Python that prints a warning on stderr still counts
    $probe = "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')"
    $tries = @(@("python"), @("py", "-3"))
    foreach ($v in "313", "312", "311") {
        $tries += , @("$env:LOCALAPPDATA\Programs\Python\Python$v\python.exe")
        $tries += , @("$env:ProgramFiles\Python$v\python.exe")
    }
    foreach ($t in $tries) {
        $exe, $rest = $t
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            $out = & $exe @rest -c $probe 2>$null | Select-Object -Last 1
            if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path -LiteralPath $out.Trim())) { return $out.Trim() }
        } catch { }
    }
    return $null
}

function Install-WithWinget([string]$id, [string]$what, [string[]]$extra = @()) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        return $false
    }
    Note "Installing $what with winget (from its official source, a few minutes)..."
    & winget install --id $id --exact --silent @extra --accept-package-agreements --accept-source-agreements | Out-Host
    $code = $LASTEXITCODE
    Update-PathFromRegistry
    if ($code -ne 0) { Fail "winget could not install $what (exit code $code). Install it by hand and run install.bat again." }
    return $true
}

Write-Host "Edge GEX Lab install" -ForegroundColor White
Write-Host ""

# 1. Python
Step 1 "Python 3.11 or newer"
$py = Find-Python
if (-not $py) {
    Note "Python 3.11 or newer was not found on this computer."
    if (-not (Ask "Install Python 3.13 now?")) {
        Fail "Install Python 3.11 or newer from https://www.python.org/downloads/, then run install.bat again."
    }
    if (-not (Install-WithWinget "Python.Python.3.13" "Python 3.13" @("--scope", "user"))) {
        Fail "winget is not available here. Install Python 3.11 or newer from https://www.python.org/downloads/, then run install.bat again."
    }
    $py = Find-Python
    if (-not $py) { Fail "Python was installed but cannot be found yet. Close this window and run install.bat again." }
}
Note $py

# 2. Python environment and packages
Step 2 "Python environment and packages (a minute the first time)"
$venv = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venv)) {
    & $py -m venv .venv
    if ($LASTEXITCODE -ne 0) { Fail "Could not create the Python environment in .venv." }
}
& $venv -m pip install --quiet --disable-pip-version-check --upgrade pip
& $venv -m pip install --quiet --disable-pip-version-check -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "Installing the Python packages failed. Check the internet connection and run install.bat again." }

# 3. Web page: prebuilt in the release zip; a git clone builds it with Node.js
Step 3 "Web page"
$dist = Join-Path $root "web\dist\index.html"
$srcNewer = $false
if (Test-Path -LiteralPath $dist) {
    $built = (Get-Item -LiteralPath $dist).LastWriteTime
    $inputs = @(Get-ChildItem web\src -Recurse -File) + @(Get-Item web\index.html, web\package.json, web\package-lock.json, web\vite.config.ts -ErrorAction SilentlyContinue)
    $srcNewer = [bool]($inputs | Where-Object { $_.LastWriteTime -gt $built } | Select-Object -First 1)
}
if ((Test-Path -LiteralPath $dist) -and -not ($srcNewer -and (Get-Command npm -ErrorAction SilentlyContinue))) {
    Note "Prebuilt page found, Node.js not needed."
} else {
    if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
        Note "This copy has no prebuilt page, so it needs Node.js to build one (the release zip does not)."
        if (-not (Ask "Install Node.js LTS now?")) {
            Fail "Download the release zip from https://github.com/simonro/Edge-GEX-Lab/releases/latest (it needs no Node.js), or install Node.js LTS from https://nodejs.org/ and run install.bat again."
        }
        if (-not (Install-WithWinget "OpenJS.NodeJS.LTS" "Node.js LTS (Windows asks for permission)")) {
            Fail "winget is not available here. Install Node.js LTS from https://nodejs.org/ and run install.bat again."
        }
        if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { Fail "Node.js was installed but cannot be found yet. Close this window and run install.bat again." }
    }
    Push-Location web
    try {
        & npm ci --no-audit --no-fund --loglevel=error
        if ($LASTEXITCODE -ne 0) {
            Note "Retrying with npm install"   # an older npm can reject a lock file written by a newer one
            & npm install --no-audit --no-fund --loglevel=error
            if ($LASTEXITCODE -ne 0) { Fail "Installing the web packages failed." }
        }
        & npm run build --silent
        if ($LASTEXITCODE -ne 0) { Fail "The web build failed. See the README section on Smart App Control if it mentions an Application Control policy." }
    } finally { Pop-Location }
}

# 4. Keys file
Step 4 "Keys file (.env)"
if (Test-Path ".env") {
    Note ".env already exists, left as it is."
} else {
    Copy-Item ".env.example" ".env"
    Note "Created. Open .env and paste your Alpaca key and secret (every map needs them)."
}

# 5. Desktop shortcut
Step 5 "Desktop shortcut"
if ($NoShortcut -or $env:GEXLAB_NO_SHORTCUT -eq "1") {
    Note "Skipped."
} else {
    try {
        $desk = [Environment]::GetFolderPath("Desktop")
        $lnk = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $desk "Edge GEX Lab.lnk"))
        $lnk.TargetPath = Join-Path $root "launch.bat"
        $lnk.WorkingDirectory = $root
        $lnk.IconLocation = (Join-Path $root "assets\gexlab.ico") + ",0"
        $lnk.Description = "Start Edge GEX Lab on http://127.0.0.1:8240"
        $lnk.Save()
        Note "Edge GEX Lab is on your desktop. Double-click it to start the app next time."
    } catch {
        Note "Could not create the shortcut ($($_.Exception.Message)). Start the app with launch.bat."
    }
}

Write-Host ""
Write-Host "Install finished. A new install starts empty: no saved maps and no history." -ForegroundColor White
exit 0
