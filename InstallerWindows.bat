@echo off
setlocal EnableExtensions DisableDelayedExpansion
title ReBalance of Souls - installer
rem ===========================================================================
rem  ReBalance of Souls -- Windows installer
rem
rem  1. Finds Git, and Python 3.8+ with tkinter. Installs only what is missing,
rem     with winget, for this Windows user. It never uninstalls anything.
rem  2. Opens the installer's window (installer\installer_gui.py, beside this
rem     file in the ZIP), which does the rest and shows how it goes:
rem     downloads the patch into BROS-Patch\ next to this file -- the current
rem     files only, from GitHub's download network when the patch has a
rem     release, in small pieces that are kept as they arrive, so a dropped
rem     connection costs nothing and running the installer again continues
rem     where it stopped -- and puts a "ReBalance of Souls" shortcut on the
rem     desktop. Its log: AppData\Local\BROS Launcher\logs\installer.log;
rem     "Copy report" puts a summary on the clipboard for Discord.
rem  3. Without the window (installer\ missing, or BROS_CONSOLE=1), this
rem     console does it all itself, the files from git in batches.
rem
rem  Run it again at any time: it repairs and updates BROS-Patch\ in place,
rem  downloads only what changed, and keeps the launcher's settings
rem  (Json\config.json).
rem
rem  BROS_REPO_URL overrides where the patch is downloaded from,
rem  BROS_NO_SHORTCUT=1 skips the desktop shortcut, and BROS_CONSOLE=1 keeps
rem  everything in this console.
rem ===========================================================================

cd /d "%~dp0"
set "REPO_URL=https://github.com/reBalance-Of-Souls/BROS-Patch.git"
if defined BROS_REPO_URL set "REPO_URL=%BROS_REPO_URL%"
set "DEST=%~dp0BROS-Patch"
set "LAUNCHER=Bleach Rebirth of Souls Community Patch.py"
rem  Windows' own tools by full path: a PATH that lists another find.exe or
rem  where.exe first (Cygwin, MSYS, some Git setups) must not change them.
set "SYS=%SystemRoot%\System32"
set "PS=%SYS%\WindowsPowerShell\v1.0\powershell.exe"
rem  The batched download below is PowerShell code kept at the end of this
rem  file; PowerShell reads it from here.
set "BROS_SELF=%~f0"
rem  A connection slower than 1 KB/s for a whole minute counts as dropped, so
rem  a stalled download is retried instead of hanging forever.
set "NET=-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60"

echo.
echo   ReBalance of Souls - installer
echo   ==============================
echo.

rem  Double-clicking the .bat inside the ZIP runs it from a temporary copy that
rem  Windows deletes later -- and the patch would be downloaded there too.
echo "%~dp0" | "%SYS%\find.exe" /i "\Temp1_" >nul && goto in_zip
echo "%~dp0" | "%SYS%\find.exe" /i "\Rar$" >nul && goto in_zip
echo "%~dp0" | "%SYS%\find.exe" /i "\7zO" >nul && goto in_zip

rem --- The installer's window ------------------------------------------------
rem  This console only finds Git and Python, installing what is missing; the
rem  window does the rest. pythonw.exe: no second console behind the window.
set "GUI=%~dp0installer\installer_gui.py"
if defined BROS_CONSOLE goto console
if not exist "%GUI%" goto console
echo   Checking for Git and Python...
echo.
call :need_git || goto fail
call :need_python || goto fail
for %%P in ("%PYEXE%") do set "PYW=%%~dpPpythonw.exe"
if not exist "%PYW%" set "PYW=%PYEXE%"
set "SC_ARG="
if defined BROS_NO_SHORTCUT set "SC_ARG=--no-shortcut"
echo.
echo   Opening the installer window...
start "" "%PYW%" "%GUI%" --git "%GIT%" --python "%PYEXE%" --dest "%DEST%" --repo "%REPO_URL%" --bat "%~f0" %SC_ARG%
if errorlevel 1 goto console
exit /b 0

rem --- Everything in this console --------------------------------------------
:console
echo "%~dp0" | "%SYS%\find.exe" /i "\OneDrive" >nul && (
    echo   Warning: this folder is inside OneDrive, which would upload the
    echo   whole patch - about 7 GB - to your OneDrive. A folder such as
    echo   C:\Games is a better place for it. Close this window to move it.
    echo.
)

echo   Before your first launch, copy your "BLEACH Rebirth of Souls" game
echo   folder somewhere safe. The launcher's Repair button restores from it.
echo.
pause
echo.

rem --- Git and Python ---------------------------------------------------------
call :need_git || goto fail
call :need_python || goto fail

rem --- The patch -------------------------------------------------------------
rem  Three ways in, one way out. Each way first gets the patch's history
rem  without the files (about 1 MB), then :get_files downloads the files in
rem  batches, then :place_files puts them in the folder.
if exist "%DEST%\.git\" goto update
if exist "%DEST%\" goto convert

echo.
echo Downloading the patch into "%DEST%"
echo About 7 GB. If it gets interrupted, run the installer again: it
echo continues where it stopped.
echo.
"%GIT%" %NET% -c core.longpaths=true clone --filter=blob:none --no-checkout --progress "%REPO_URL%" "%DEST%"
if errorlevel 1 goto download_failed
"%GIT%" -C "%DEST%" config core.longpaths true
goto get_files

:update
echo.
echo BROS-Patch is already there: updating it in place. Your launcher settings
echo are kept.
echo.
rem  core.longpaths: the patch has Effect\spfx\... paths longer than the
rem  260 characters Windows allows by default.
"%GIT%" -C "%DEST%" config core.longpaths true
"%GIT%" -C "%DEST%" remote set-url origin "%REPO_URL%" 2>nul || "%GIT%" -C "%DEST%" remote add origin "%REPO_URL%"
rem  The history only, as for a new download. A folder from the first
rem  installers holds every file's history, and its update would otherwise
rem  arrive as ONE download of several GB, thrown away whole if the
rem  connection drops. The files then come in the batches of :get_files.
"%GIT%" -C "%DEST%" config remote.origin.promisor true
"%GIT%" -C "%DEST%" config remote.origin.partialclonefilter blob:none
"%GIT%" -C "%DEST%" %NET% fetch --filter=blob:none --progress origin
if errorlevel 1 goto download_failed
goto get_files

:convert
rem  A BROS-Patch folder that is not a git download -- copied by hand, or
rem  left by an old installer that was closed halfway. Make it one in place;
rem  a file of the patch that is already there is replaced, anything else
rem  in the folder is left alone.
echo.
echo BROS-Patch exists but was not downloaded with git: turning it into a
echo proper download in place. About 7 GB.
echo.
"%GIT%" -C "%DEST%" init -q
"%GIT%" -C "%DEST%" config core.longpaths true
"%GIT%" -C "%DEST%" remote add origin "%REPO_URL%" 2>nul || "%GIT%" -C "%DEST%" remote set-url origin "%REPO_URL%"
rem  Mark origin as a partial-clone remote, as "clone --filter" does, so the
rem  files can be fetched later on their own.
"%GIT%" -C "%DEST%" config remote.origin.promisor true
"%GIT%" -C "%DEST%" config remote.origin.partialclonefilter blob:none
"%GIT%" -C "%DEST%" %NET% fetch --filter=blob:none --progress origin
if errorlevel 1 goto download_failed
goto get_files

:get_files
rem  Without this step git would fetch every missing file in ONE request when
rem  the files are put in place -- about 7 GB that is thrown away whole if
rem  the connection drops even once. Batches of about 8 MB are kept as soon
rem  as each one arrives, so a drop costs one batch, the batch is retried,
rem  and a later run of the installer resumes from what is already there.
echo.
echo Downloading the patch files...
echo.
if not exist "%PS%" goto place_files
"%PS%" -NoProfile -ExecutionPolicy Bypass -Command "iex (((Get-Content -LiteralPath $env:BROS_SELF) -match '^::PS' -replace '^::PS ?','') -join [char]10)"
if errorlevel 1 goto download_failed

:place_files
"%GIT%" -C "%DEST%" %NET% checkout -q -f -B main --track origin/main
if errorlevel 1 goto download_failed
rem  The launcher runs "git pull", which needs the branch to follow origin/main.
"%GIT%" -C "%DEST%" branch -q --set-upstream-to=origin/main

:patch_ok
echo.
echo Patch:  %DEST%

rem --- Desktop shortcut ------------------------------------------------------
rem  It runs python.exe on the launcher rather than opening the .py file, so
rem  the launcher starts even on a PC where .py files open in a text editor.
rem  python.exe and not pythonw.exe: the launcher shows its console window
rem  when something goes wrong, and needs one to do that.
set "LAUNCHER_PATH=%DEST%\%LAUNCHER%"
if defined BROS_NO_SHORTCUT goto done
"%PS%" -NoProfile -Command "$dir = $env:BROS_SHORTCUT_DIR; if (-not $dir) { $dir = [Environment]::GetFolderPath('Desktop') }; $s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $dir 'ReBalance of Souls.lnk')); $s.TargetPath = $env:PYEXE; $s.Arguments = [char]34 + $env:LAUNCHER_PATH + [char]34; $s.WorkingDirectory = $env:DEST; $s.IconLocation = (Join-Path $env:DEST 'ressources\pimplin.ico'); $s.Save()" >nul 2>&1
if errorlevel 1 goto no_shortcut
echo Shortcut: "ReBalance of Souls" on your desktop
goto done
:no_shortcut
echo The desktop shortcut could not be created. Start the launcher by
echo double-clicking "%LAUNCHER%" in the BROS-Patch folder.

:done
echo.
echo   Done. Start the launcher from the "ReBalance of Souls" shortcut. It
echo   updates itself every time it starts, so there is no need to run this
echo   installer again unless something is broken.
echo.
pause
exit /b 0

:in_zip
echo   This installer is running from inside the ZIP file. Extract the ZIP
echo   first -- right-click it, "Extract All..." -- then run
echo   InstallerWindows.bat from the extracted folder.
goto fail

:download_failed
echo.
echo error: the download did not finish; the reason is just above. Check your
echo        internet connection, then run this installer again. Everything
echo        downloaded so far is kept: it continues where it stopped.
goto fail

:fail
echo.
echo   The installation did not finish. Fix the problem above, then run this
echo   installer again.
echo.
pause
exit /b 1

rem ===========================================================================
rem  Subroutines
rem ===========================================================================

:need_git
rem  Git, installed with winget when it is missing. Sets GIT.
call :find_git && goto have_git
echo Git is not installed. Installing it...
call :winget_install Git.Git || exit /b 1
call :find_git && goto have_git
echo.
echo error: Git was installed but cannot be found. Close this window and run
echo        the installer again. If it still fails, install Git by hand from
echo        https://git-scm.com/download/win
exit /b 1
:have_git
echo Git:    %GIT%
exit /b 0

:need_python
rem  Python 3.8+ with tkinter, installed with winget when it is missing. Sets
rem  PYEXE.
call :find_python && goto have_python
echo Python with tkinter is not installed. Installing Python 3.13 for this user...
call :winget_install Python.Python.3.13 --scope user || exit /b 1
call :find_python && goto have_python
echo.
echo error: Python was installed but cannot be found. Close this window and
echo        run the installer again.
exit /b 1
:have_python
echo Python: %PYEXE%
exit /b 0

:find_git
rem  winget puts Git on the PATH of new windows only, never on this one's; so
rem  after installing it, look where its installer puts it.
set "GIT="
for /f "delims=" %%G in ('"%SYS%\where.exe" git 2^>nul') do if not defined GIT set "GIT=%%G"
if not defined GIT if exist "%ProgramFiles%\Git\cmd\git.exe" set "GIT=%ProgramFiles%\Git\cmd\git.exe"
if not defined GIT if exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" set "GIT=%LOCALAPPDATA%\Programs\Git\cmd\git.exe"
if not defined GIT if exist "%ProgramFiles(x86)%\Git\cmd\git.exe" set "GIT=%ProgramFiles(x86)%\Git\cmd\git.exe"
if not defined GIT exit /b 1
exit /b 0

:find_python
rem  Same PATH problem as Git, so the usual install folders are searched too.
call :try_python py -3 && exit /b 0
call :try_python python && exit /b 0
call :try_python "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3 && exit /b 0
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*" "%LOCALAPPDATA%\Python\pythoncore-3*") do (
    call :try_python "%%~D\python.exe" && exit /b 0
)
exit /b 1

:try_python
rem  %1 = interpreter, %2 = optional version switch. Accepted only when it is
rem  Python 3.8 or newer AND has tkinter, which the launcher's window needs.
rem  PYEXE is the python.exe behind it: py.exe only starts another program,
rem  and the shortcut needs the interpreter itself.
set "PYEXE="
for /f "usebackq delims=" %%E in (`call "%~1" %2 -c "import sys, tkinter; sys.version_info >= (3, 8) and print(sys.executable)" 2^>nul`) do set "PYEXE=%%E"
if defined PYEXE exit /b 0
exit /b 1

:winget_install
rem  %1 = package id, %2 %3 = extra winget arguments
"%SYS%\where.exe" winget >nul 2>&1 || goto no_winget
winget install --id %1 -e --source winget --accept-source-agreements --accept-package-agreements %2 %3
rem  winget's exit code is not a reliable answer ("already installed" is an
rem  error, for one), so the caller looks for the program again instead.
exit /b 0
:no_winget
echo.
echo error: winget is not available on this PC, so %1 cannot be installed
echo        automatically. Install it by hand, then run this installer again:
echo          Git:    https://git-scm.com/download/win
echo          Python: https://www.python.org/downloads/windows/
exit /b 1

rem ===========================================================================
rem  The batched download (PowerShell). cmd never runs these lines: they are
rem  after the last "exit /b", and "::" lines are comments to cmd anyway.
rem  :get_files hands them to PowerShell with the "::PS" prefix removed.
rem  Inputs: GIT, DEST, REPO_URL. Exit 0 = every file of origin/main is here.
rem  (No percent sign may appear below: cmd would still try to expand it.)
rem ===========================================================================
::PS $ErrorActionPreference = 'Continue'
::PS $git = $env:GIT
::PS $dest = $env:DEST
::PS $net = @('-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=60')
::PS function Git-Out { & $git -C $dest @args 2>$null }
::PS
::PS $target = @(Git-Out rev-parse --verify -q 'origin/main^{commit}')[0]
::PS if (-not $target) { Write-Host 'error: the patch download has no origin/main branch.'; exit 1 }
::PS
::PS # The files origin/main needs that are not here yet. rev-list only lists
::PS # them; it never downloads anything.
::PS function Get-Missing {
::PS     @(Git-Out rev-list --objects --missing=print --no-walk $target |
::PS       Where-Object { $_.StartsWith('?') } | ForEach-Object { $_.Substring(1) })
::PS }
::PS $missing = Get-Missing
::PS if ($missing.Count -eq 0) { Write-Host 'All patch files are already here.'; exit 0 }
::PS
::PS # File sizes, for batches of about 8 MB: one small request to GitHub's API.
::PS # Without it (another host, no API access) every file counts as 1 MB.
::PS $sizes = @{}
::PS if ($env:REPO_URL -match 'github\.com[/:]([^/]+)/([^/]+?)(\.git)?/?$') {
::PS     $tree = @(Git-Out rev-parse ($target + '^{tree}'))[0]
::PS     $api = 'https://api.github.com/repos/{0}/{1}/git/trees/{2}?recursive=1' -f $Matches[1], $Matches[2], $tree
::PS     try {
::PS         [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
::PS         $listing = Invoke-RestMethod -Uri $api -TimeoutSec 60 -UseBasicParsing -Headers @{ 'User-Agent' = 'ReBalance-of-Souls-installer' }
::PS         foreach ($e in $listing.tree) { if ($e.type -eq 'blob') { $sizes[$e.sha] = [long]$e.size } }
::PS     } catch { }
::PS }
::PS function Size-Of($o) { if ($sizes.ContainsKey($o)) { $sizes[$o] } else { 1MB } }
::PS
::PS $limit = 8MB
::PS $batches = New-Object System.Collections.Generic.List[object]
::PS $cur = New-Object System.Collections.Generic.List[string]
::PS $curBytes = 0
::PS $totalBytes = 0
::PS foreach ($o in $missing) {
::PS     $s = Size-Of $o
::PS     $totalBytes += $s
::PS     if ($cur.Count -gt 0 -and (($curBytes + $s) -gt $limit -or $cur.Count -ge 200)) {
::PS         $batches.Add($cur.ToArray())
::PS         $cur = New-Object System.Collections.Generic.List[string]
::PS         $curBytes = 0
::PS     }
::PS     $cur.Add($o)
::PS     $curBytes += $s
::PS }
::PS if ($cur.Count -gt 0) { $batches.Add($cur.ToArray()) }
::PS
::PS # One request per batch. A failed batch is retried after a pause and split
::PS # in two, so a bad line ends up fetching one file at a time. Eight
::PS # failures in a row end this run; what arrived so far stays on disk.
::PS $i = 0
::PS $fails = 0
::PS $doneFiles = 0
::PS $doneBytes = 0
::PS while ($i -lt $batches.Count) {
::PS     $b = @($batches[$i])
::PS     $bBytes = 0
::PS     foreach ($o in $b) { $bBytes += Size-Of $o }
::PS     Write-Host ('Patch files: {0} of {1} done ({2:N0} of {3:N0} MB). Next: {4} file(s), {5:N1} MB' -f $doneFiles, $missing.Count, ($doneBytes / 1MB), ($totalBytes / 1MB), $b.Count, ($bBytes / 1MB))
::PS     # The ids go on the command line, not through --stdin: Windows PowerShell ends
::PS     # every line it pipes with CR LF, and git keeps the CR, so each id became an
::PS     # "invalid refspec". A batch is at most 200 ids, about 8 KB of command line.
::PS     & $git -C $dest @net fetch --progress origin --no-tags --recurse-submodules=no --filter=blob:none @b
::PS     if ($LASTEXITCODE -eq 0) {
::PS         $doneFiles += $b.Count
::PS         $doneBytes += $bBytes
::PS         $fails = 0
::PS         $i++
::PS         continue
::PS     }
::PS     $fails++
::PS     if ($fails -ge 8) {
::PS         Write-Host ''
::PS         Write-Host ('The connection failed {0} times in a row. {1} of {2} files are downloaded and kept.' -f $fails, $doneFiles, $missing.Count)
::PS         exit 1
::PS     }
::PS     if ($b.Count -gt 1) {
::PS         $h = [int][math]::Floor($b.Count / 2)
::PS         $batches[$i] = @($b[0..($h - 1)])
::PS         $batches.Insert($i + 1, @($b[$h..($b.Count - 1)]))
::PS     }
::PS     $wait = [math]::Min(60, 5 * $fails)
::PS     Write-Host ('That batch did not arrive (attempt {0} of 8). Trying again in {1} seconds with a smaller batch...' -f $fails, $wait)
::PS     Start-Sleep -Seconds $wait
::PS }
::PS
::PS $left = (Get-Missing).Count
::PS if ($left -gt 0) { Write-Host ('error: {0} patch file(s) are still missing.' -f $left); exit 1 }
::PS Write-Host ('Patch files: all {0} downloaded.' -f $missing.Count)
::PS exit 0
