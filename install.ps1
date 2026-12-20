# Shiel one-click bootstrap installer for Windows (PowerShell).
#
# Usage (one-line install, no administrator rights required):
#   irm https://raw.githubusercontent.com/shiel-app/shiel-app/main/install.ps1 | iex
#
# Flags:
#   -BootstrapOnly   Install uv/Python/repo/venv and the `shiel` command, then exit (used by Shiel Desktop)
#   -NoOpen          Start the Setup Wizard without auto-opening a browser
#   -Listen <addr>   Bind address for the Setup Wizard (default 127.0.0.1)
#   -Port <num>      Port for the Setup Wizard (default 8099)
#   -AppDir <path>   Install directory (default %LOCALAPPDATA%\Shiel\app)
#
# Re-running it updates an existing install to $env:SHIEL_REPO_BRANCH (a branch or a tag); venv,
# models, bin, data and jobs are kept. `shiel update` does this for the newest release.

param(
    [switch]$BootstrapOnly,
    [switch]$NoOpen,
    [string]$Listen = "127.0.0.1",
    [int]$Port = 8099,
    [string]$AppDir = ""
)

$ErrorActionPreference = "Stop"

$RepoOwner  = if ($env:SHIEL_REPO_OWNER)  { $env:SHIEL_REPO_OWNER }  else { "shiel-app" }
$RepoName   = if ($env:SHIEL_REPO_NAME)   { $env:SHIEL_REPO_NAME }   else { "shiel-app" }
$RepoBranch = if ($env:SHIEL_REPO_BRANCH) { $env:SHIEL_REPO_BRANCH } else { "main" }

$ShielRoot = Join-Path $env:LOCALAPPDATA "Shiel"
$BinDir    = Join-Path $ShielRoot "bin"
if (-not $AppDir) {
    $AppDir = if ($env:SHIEL_APP_DIR) { $env:SHIEL_APP_DIR } else { Join-Path $ShielRoot "app" }
}

Write-Host "Note: Windows is not supported yet (Shiel 0.1.x supports macOS and Linux). This installer is experimental." -ForegroundColor Yellow

function Say($msg)  { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Note($msg) { Write-Host "    $msg" }

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$env:PATH = "$BinDir;$env:USERPROFILE\.local\bin;$env:PATH"

# 1. Use local checkout if running directly from repo, else download archive from GitHub
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { "" }
$UseScriptDir = $false
if ($ScriptDir -and (Test-Path (Join-Path $ScriptDir "server.py")) -and (Test-Path (Join-Path $ScriptDir "setup_server.py"))) {
    $AppDir = $ScriptDir
    $UseScriptDir = $true
}
$AppDir = $AppDir.TrimEnd('\', '/')

# 1a. Serialize concurrent bootstraps of the same install dir (Shiel Desktop runs one in the
#     background while the Setup Wizard's "Prepare Shiel runtime" step may start another).
#     Atomic directory-create lock holding our PID; stale when that PID is gone or no PID after 15 s.
#     setup_apply.py reads the same files (see bootstrap_lock_paths()):
#       <parent>\.<name>.bootstrap.lock\pid   present while a bootstrap runs
#       <parent>\.<name>.bootstrap.status     "running <pid>" | "ok" | "fail <code>"
$AppParent = Split-Path -Parent $AppDir
New-Item -ItemType Directory -Force -Path $AppParent | Out-Null
$LockBase   = Join-Path $AppParent ("." + (Split-Path -Leaf $AppDir) + ".bootstrap")
$LockDir    = "$LockBase.lock"
$StatusFile = "$LockBase.status"
$script:LockHeld = $false

function Test-LockStale {
    $pidFile = Join-Path $LockDir "pid"
    if (Test-Path $pidFile) {
        $lockPid = (Get-Content -Raw -ErrorAction SilentlyContinue $pidFile)
        if ($lockPid) { $lockPid = $lockPid.Trim() }
        if ($lockPid -and (Get-Process -Id ([int]$lockPid) -ErrorAction SilentlyContinue)) { return $false }
        return $true
    }
    $item = Get-Item -ErrorAction SilentlyContinue $LockDir
    if (-not $item) { return $true }
    return ((Get-Date) - $item.LastWriteTime).TotalSeconds -gt 15
}

function Release-BootstrapLock {
    if ($script:LockHeld) {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $LockDir
        $script:LockHeld = $false
    }
}

$WaitedForOther = $false
while ($true) {
    try {
        New-Item -ItemType Directory -Path $LockDir -ErrorAction Stop | Out-Null
        break
    } catch {
        if (Test-LockStale) {
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $LockDir
            continue
        }
        if (-not $WaitedForOther) {
            Say "Waiting for another Shiel setup step that is preparing $AppDir"
            $WaitedForOther = $true
        }
        Start-Sleep -Milliseconds 500
    }
}
Set-Content -Path (Join-Path $LockDir "pid") -Value $PID -Encoding ASCII
$script:LockHeld = $true
$PrevStatus = if (Test-Path $StatusFile) { (Get-Content -Raw $StatusFile).Trim() } else { "" }
Set-Content -Path $StatusFile -Value "running $PID" -Encoding ASCII

try {

if ($WaitedForOther -and $BootstrapOnly -and $PrevStatus -eq "ok" -and (Test-Path (Join-Path $AppDir "venv\Scripts\python.exe"))) {
    Set-Content -Path $StatusFile -Value "ok" -Encoding ASCII
    Release-BootstrapLock
    Note "Shiel runtime was already prepared at $AppDir"
    exit 0
}

# Top-level entries of $AppDir that hold what Shiel made at run time, never replaced by an update:
# the Python environment, downloaded models and llama.cpp binaries, chat data and jobs.
$RuntimeEntries = @("venv", ".venv", "models", "bin", "data", "jobs", "logs", "node_modules", ".shiel-ref", ".shiel-files")

function Test-RuntimeEntry($name) {
    if (-not $name -or $name -eq "." -or $name -eq ".." -or $name.Contains("/") -or $name.Contains("\")) { return $true }
    return ($RuntimeEntries -contains $name)
}

# Bring a git checkout to $RepoBranch (a branch or a tag). Installer-made clones are shallow and may be
# detached at a tag, so fetch the ref and check it out. Local changes, or a full clone on another
# branch, are left alone. Returns $true when the checkout now matches $RepoBranch.
function Update-GitCheckout {
    $ErrorActionPreference = "Continue"   # git reports progress on stderr; only exit codes count here
    $dirty = & git -C $AppDir status --porcelain --untracked-files=no 2>$null
    if ($dirty) { Note "$AppDir has local changes; leaving it as it is."; return $false }
    $shallow = ((& git -C $AppDir rev-parse --is-shallow-repository 2>$null) -eq "true")
    if ($shallow) { & git -C $AppDir fetch --depth 1 origin $RepoBranch | Out-Host } else { & git -C $AppDir fetch origin $RepoBranch | Out-Host }
    if ($LASTEXITCODE -ne 0) { Note "Could not fetch $RepoBranch; continuing with local copy."; return $false }
    $cur = & git -C $AppDir symbolic-ref -q --short HEAD 2>$null
    if ($cur -eq $RepoBranch -and -not $shallow) {
        & git -C $AppDir merge --ff-only FETCH_HEAD | Out-Host
    } elseif ($cur -eq $RepoBranch) {
        & git -C $AppDir reset -q --hard FETCH_HEAD | Out-Host
    } elseif (-not $cur -or $shallow) {
        & git -C $AppDir checkout -q --detach FETCH_HEAD | Out-Host
    } else {
        Note "$AppDir is on branch $cur; not switching it to $RepoBranch."
        return $false
    }
    if ($LASTEXITCODE -ne 0) { Note "Could not move to $RepoBranch; continuing with local copy."; return $false }
    return $true
}

# Download $RepoBranch as a zip and put its code into $AppDir. On an existing install the code from
# the old archive (listed in .shiel-files) and the new one is replaced; runtime folders stay.
function Install-Archive {
    $TmpZip = Join-Path $env:TEMP ("shiel-" + [guid]::NewGuid().ToString("N") + ".zip")
    $TmpDir = Join-Path $env:TEMP ("shiel-" + [guid]::NewGuid().ToString("N"))
    try {
        $ZipUrl = "https://github.com/$RepoOwner/$RepoName/archive/$RepoBranch.zip"   # a branch or a tag
        Note "Fetching $ZipUrl"
        for ($try = 1; $try -le 5; $try++) {
            try {
                Invoke-WebRequest -UseBasicParsing -Uri $ZipUrl -OutFile $TmpZip
                break
            } catch {
                if ($try -eq 5) { throw }
                Note "Download failed ($($_.Exception.Message)). Trying again ($try of 5)."
                Start-Sleep -Seconds 3
            }
        }
        Expand-Archive -Path $TmpZip -DestinationPath $TmpDir -Force
        $Inner = Get-ChildItem -Path $TmpDir -Directory | Select-Object -First 1
        if (-not $Inner -or -not (Test-Path (Join-Path $Inner.FullName "server.py"))) {
            throw "Downloaded archive did not contain Shiel."
        }
        New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
        $NewNames = @(Get-ChildItem -Force -Path $Inner.FullName | ForEach-Object { $_.Name })
        if (Test-Path (Join-Path $AppDir "server.py")) {
            $Names = @($NewNames)
            $Manifest = Join-Path $AppDir ".shiel-files"
            if (Test-Path $Manifest) { $Names += @(Get-Content $Manifest) }
            foreach ($name in ($Names | Sort-Object -Unique)) {
                if (Test-RuntimeEntry $name) { continue }
                $target = Join-Path $AppDir $name
                if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
            }
        }
        Copy-Item -Path (Join-Path $Inner.FullName "*") -Destination $AppDir -Recurse -Force
        Set-Content -Path (Join-Path $AppDir ".shiel-files") -Value $NewNames -Encoding ASCII
    } finally {
        Remove-Item -Force -ErrorAction SilentlyContinue $TmpZip
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $TmpDir
    }
}

if ($UseScriptDir) {
    Say "Using Shiel folder at $AppDir"
} else {
    $HasGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
    $CodeUpdated = $true
    if ((Test-Path (Join-Path $AppDir ".git")) -and $HasGit) {
        Say "Updating Shiel in $AppDir to $RepoBranch"
        $CodeUpdated = Update-GitCheckout
    } elseif (Test-Path (Join-Path $AppDir ".git")) {
        Note "$AppDir is a git checkout but git isn't available; leaving it as it is."
        $CodeUpdated = $false
    } else {
        if (Test-Path (Join-Path $AppDir "server.py")) { Say "Updating Shiel in $AppDir to $RepoBranch" } else { Say "Downloading Shiel into $AppDir" }
        Install-Archive
    }
    if ($CodeUpdated) {
        Set-Content -Path (Join-Path $AppDir ".shiel-ref") -Value $RepoBranch -Encoding ASCII   # the branch or tag this install came from
    }
    $InstalledVersion = if (Test-Path (Join-Path $AppDir "VERSION")) { (Get-Content -Raw (Join-Path $AppDir "VERSION")).Trim() } else { "(unknown version)" }
    Note "Shiel $InstalledVersion in $AppDir"
}

# 2. Ensure uv (standalone Python manager)
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $UvCmd) {
    Say "Installing uv (fast Python runtime manager, no admin needed)"
    try {
        $env:UV_INSTALL_DIR = $BinDir
        $env:UV_NO_MODIFY_PATH = "1"
        for ($try = 1; $try -le 3; $try++) {
            try {
                Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
                break
            } catch {
                if ($try -eq 3) { throw }
                Start-Sleep -Seconds 3
            }
        }
        $UvCmd = Get-Command uv -ErrorAction SilentlyContinue
    } catch {
        Note "Could not install uv; falling back to system Python 3.11+. Reason: $($_.Exception.Message)"
    }
}

# 3. Create venv & install dependencies
$VenvDir = Join-Path $AppDir "venv"
$VenvPy  = Join-Path $VenvDir "Scripts\python.exe"

Say "Setting up Shiel's private Python environment"
if ($UvCmd) {
    if (-not (Test-Path $VenvPy)) {
        & $UvCmd.Source venv --python 3.12 $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) { throw "Creating Shiel's Python environment failed (uv exit $LASTEXITCODE)." }
    }
    & $UvCmd.Source pip install --python $VenvPy -r (Join-Path $AppDir "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Installing Shiel's Python packages failed (uv exit $LASTEXITCODE)." }
} else {
    # Pick the first real Python 3.11+: the py launcher, then python on PATH.
    # Skip the Microsoft Store stub (WindowsApps) and anything older than 3.11.
    $PyExe = $null
    $PyChecks = "import sys;sys.exit(0 if sys.version_info>=(3,11) else 1)"
    $Candidates = @()
    foreach ($v in @("3.12", "3.11")) {
        $pl = Get-Command py -ErrorAction SilentlyContinue
        if ($pl) { $Candidates += ,@($pl.Source, "-$v") }
    }
    $pyOnPath = Get-Command python -All -ErrorAction SilentlyContinue
    foreach ($c in @($pyOnPath)) {
        if ($c.Source -and $c.Source -notlike "*\WindowsApps\*") { $Candidates += ,@($c.Source) }
    }
    # A missing runtime (e.g. "py -3.12" with only 3.11) writes to stderr; under the
    # script-wide Stop that would be a terminating error, so probe under Continue.
    $ErrorActionPreference = "Continue"
    foreach ($c in $Candidates) {
        $extra = @($c | Select-Object -Skip 1)
        try { & $c[0] @extra -c $PyChecks 2>$null } catch { $global:LASTEXITCODE = 1 }
        if ($LASTEXITCODE -eq 0) { $PyExe = $c; break }
    }
    $ErrorActionPreference = "Stop"
    if (-not $PyExe) { throw "Python 3.11+ was not found and uv could not be installed. Install Python 3.12 from python.org and re-run." }
    if (-not (Test-Path $VenvPy)) {
        $extra = @($PyExe | Select-Object -Skip 1)
        & $PyExe[0] @extra -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPy)) { throw "Creating Shiel's Python environment failed (venv exit $LASTEXITCODE)." }
    }
    & $VenvPy -m pip install -r (Join-Path $AppDir "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Installing Shiel's Python packages failed (pip exit $LASTEXITCODE)." }
}

# 4. Install the `shiel` command wrapper
Say "Installing the 'shiel' command in $BinDir\shiel.cmd"
$Wrapper = "@echo off`r`n`"$VenvPy`" -I `"$AppDir\shielctl.py`" %*`r`n"
# cmd.exe reads the wrapper in the OEM code page; ASCII turned non-ASCII profile
# paths into "?". Never write a BOM (cmd would choke on the first line).
$WrapEnc = New-Object System.Text.UTF8Encoding($false)
try {
    $oem = [Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage
    if ($oem -ne 65001) { $WrapEnc = [Text.Encoding]::GetEncoding($oem) }
} catch { }
[IO.File]::WriteAllText((Join-Path $BinDir "shiel.cmd"), $Wrapper, $WrapEnc)

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath -or ($UserPath -notlike "*$BinDir*")) {
    $NewPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
}

Set-Content -Path $StatusFile -Value "ok" -Encoding ASCII
Release-BootstrapLock

} catch {
    if ($script:LockHeld) {
        Set-Content -Path $StatusFile -Value "fail 1" -Encoding ASCII -ErrorAction SilentlyContinue
        Release-BootstrapLock
    }
    throw
} finally {
    if ($script:LockHeld) {
        # exit without reaching "ok" (e.g. a native command failure path)
        Set-Content -Path $StatusFile -Value "fail 1" -Encoding ASCII -ErrorAction SilentlyContinue
        Release-BootstrapLock
    }
}

if ($BootstrapOnly) {
    Note "Shiel runtime ready at $AppDir"
    exit 0
}

# 5. Launch the interactive web Setup Wizard
Say "Opening the Shiel Setup Wizard"
$WizardArgs = @("-I", (Join-Path $AppDir "setup_server.py"), "--listen", $Listen, "--port", "$Port")
if (-not $NoOpen -and $Listen -eq "127.0.0.1") {
    $WizardArgs += "--open"
}
& $VenvPy @WizardArgs
