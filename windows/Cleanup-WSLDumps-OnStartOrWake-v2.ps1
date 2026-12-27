<#
.SYNOPSIS
  Conservative Windows housekeeping, with optional logon and wake scheduling.
.DESCRIPTION
  Run previews by default. Use -Mode Run -Apply to delete eligible files.
  -Mode Install installs a per-user task two minutes after logon or wake.
  WSL caches and worktrees are managed separately by the Linux housekeeping script.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateSet('Install', 'Run', 'Status', 'Uninstall')]
    [string]$Mode = 'Run',
    [ValidateRange(1440, 525600)]
    [int]$OlderThanMinutes = 10080,
    [ValidateRange(1, 20)]
    [int]$KeepNewest = 3,
    [switch]$Apply,
    # Opt-in: also remove stale installers and archives from Downloads. Every deletion is logged by full path.
    [switch]$CleanDownloads,
    [switch]$IncludeArchives,
    [ValidateRange(7, 365)]
    [int]$DownloadsOlderThanDays = 14,
    [ValidateRange(1, 200)]
    [int]$LowSpaceGB = 25
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$TaskName = 'Cleanup WSL codebase-memory dumps on logon or wake'
$OldTaskName = 'Cleanup WSL codebase-memory crash dumps'
$InstallDirectory = Join-Path $env:LOCALAPPDATA 'WSLDumpCleanup'
$InstalledScript = Join-Path $InstallDirectory 'Cleanup-WSLDumps-OnStartOrWake-v2.ps1'
$LogFile = Join-Path $InstallDirectory 'cleanup.log'
$TempDirectory = Join-Path $env:LOCALAPPDATA 'Temp'

function Test-SafePath {
    param([string]$Path)
    # Reject a link/junction anywhere along the path, including the configured root.
    $current = [System.IO.Path]::GetFullPath($Path)
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
            if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $false }
        }
        $parent = [System.IO.Directory]::GetParent($current)
        if ($null -eq $parent) { break }
        $current = $parent.FullName
    }
    return $true
}

function Write-Log {
    param([string]$Message)
    if (-not (Test-SafePath $InstallDirectory)) { throw 'Log directory contains a link/junction.' }
    New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
    if (-not (Test-SafePath $LogFile) -or -not (Test-SafePath "$LogFile.1")) {
        throw 'Log file contains a link/junction.'
    }
    if ((Test-Path -LiteralPath $LogFile) -and (Get-Item -LiteralPath $LogFile).Length -gt 1MB) {
        Move-Item -LiteralPath $LogFile -Destination "$LogFile.1" -Force
    }
    $line = '{0:o} {1}' -f (Get-Date), $Message
    [System.IO.File]::AppendAllText($LogFile, $line + [Environment]::NewLine, [System.Text.UTF8Encoding]::new($false))
    Write-Host $Message
}

# Compiled .NET bulk purger for high-file-count cache trees (pnpm/npm/browser/app caches).
# Preserves every safety invariant (reparse-point rejection, VHD/swap exclusion, dual-timestamp
# cutoff, exclusive-lock check) while running ~100x faster than per-file PowerShell cmdlets
# and emitting a single summary log entry per cache root.
if (-not ('WslHousekeeping.FastPurger' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

namespace WslHousekeeping
{
    public sealed class PurgeResult
    {
        public long EligibleFiles;
        public long DeletedFiles;
        public long DeletedBytes;
        public long SkippedLocked;
        public long RemovedDirs;
    }

    public static class FastPurger
    {
        private static bool IsProtectedFile(string name)
        {
            if (name.IndexOf("swap", StringComparison.OrdinalIgnoreCase) >= 0) return true;
            string ext = Path.GetExtension(name);
            if (string.IsNullOrEmpty(ext)) return false;
            return ext.Equals(".vhd", StringComparison.OrdinalIgnoreCase)
                || ext.Equals(".vhdx", StringComparison.OrdinalIgnoreCase)
                || ext.Equals(".avhd", StringComparison.OrdinalIgnoreCase)
                || ext.Equals(".avhdx", StringComparison.OrdinalIgnoreCase);
        }

        public static PurgeResult Purge(string root, DateTime cutoff, bool apply, int maxParallelism)
        {
            var result = new PurgeResult();
            if (!Directory.Exists(root)) return result;

            var files = new List<FileInfo>();
            var subdirs = new List<DirectoryInfo>();
            var stack = new Stack<DirectoryInfo>();
            stack.Push(new DirectoryInfo(root));

            while (stack.Count > 0)
            {
                var dir = stack.Pop();
                if ((dir.Attributes & FileAttributes.ReparsePoint) != 0) continue;

                IEnumerable<FileSystemInfo> entries;
                try { entries = dir.EnumerateFileSystemInfos(); }
                catch { continue; }

                foreach (var entry in entries)
                {
                    try
                    {
                        if ((entry.Attributes & FileAttributes.ReparsePoint) != 0) continue;
                        var sub = entry as DirectoryInfo;
                        if (sub != null)
                        {
                            stack.Push(sub);
                            subdirs.Add(sub);
                        }
                        else
                        {
                            var fi = (FileInfo)entry;
                            if (IsProtectedFile(fi.Name)) continue;
                            if (fi.LastWriteTime < cutoff && fi.CreationTime < cutoff)
                            {
                                files.Add(fi);
                            }
                        }
                    }
                    catch { continue; }
                }
            }

            result.EligibleFiles = files.Count;
            if (!apply || files.Count == 0)
            {
                long previewBytes = 0;
                foreach (var f in files)
                {
                    try { previewBytes += f.Length; } catch { }
                }
                result.DeletedBytes = previewBytes;
                return result;
            }

            long deletedFiles = 0;
            long deletedBytes = 0;
            long skippedLocked = 0;

            var opts = new ParallelOptions { MaxDegreeOfParallelism = Math.Max(1, Math.Min(maxParallelism, 8)) };
            Parallel.ForEach(files, opts, fi =>
            {
                string path = fi.FullName;
                try
                {
                    using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Delete))
                    {
                        if (File.GetLastWriteTime(path) >= cutoff || File.GetCreationTime(path) >= cutoff) return;
                        long len = fs.Length;
                        File.Delete(path);
                        Interlocked.Increment(ref deletedFiles);
                        Interlocked.Add(ref deletedBytes, len);
                    }
                }
                catch
                {
                    Interlocked.Increment(ref skippedLocked);
                }
            });

            result.DeletedFiles = deletedFiles;
            result.DeletedBytes = deletedBytes;
            result.SkippedLocked = skippedLocked;

            // Prune empty subdirectories bottom-up (deepest paths first), never removing root.
            subdirs.Sort((a, b) => b.FullName.Length.CompareTo(a.FullName.Length));
            long removedDirs = 0;
            foreach (var d in subdirs)
            {
                try
                {
                    if ((d.Attributes & FileAttributes.ReparsePoint) != 0) continue;
                    bool hasEntries = false;
                    using (var en = d.EnumerateFileSystemInfos().GetEnumerator())
                    {
                        hasEntries = en.MoveNext();
                    }
                    if (!hasEntries)
                    {
                        d.Delete(false);
                        removedDirs++;
                    }
                }
                catch { }
            }
            result.RemovedDirs = removedDirs;
            return result;
        }
    }
}
'@ -Language CSharp
}

function Invoke-FastCachePurge {
    [CmdletBinding(SupportsShouldProcess = $true)]
    param(
        [string]$Root,
        [datetime]$Cutoff,
        [switch]$Apply
    )
    if (-not (Test-Path -LiteralPath $Root)) { return }
    if (-not (Test-SafePath $Root)) { Write-Log "KEEP linked path: $Root"; return }
    $doApply = [bool]$Apply
    if ($doApply -and -not $PSCmdlet.ShouldProcess($Root, 'Fast purge stale cache files')) {
        $doApply = $false
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $res = [WslHousekeeping.FastPurger]::Purge($Root, $Cutoff, $doApply, 8)
    $sw.Stop()
    if (-not $doApply) {
        if ($res.EligibleFiles -gt 0) {
            Write-Log ("PREVIEW cache {0}: {1} file(s), {2:N2} MiB eligible" -f $Root, $res.EligibleFiles, ($res.DeletedBytes / 1MB))
        }
        return
    }
    $script:RemovedBytes += $res.DeletedBytes
    $script:RemovedFiles += $res.DeletedFiles
    if ($res.DeletedFiles -gt 0 -or $res.RemovedDirs -gt 0 -or $res.SkippedLocked -gt 0) {
        Write-Log ("CLEANED cache {0}: {1} file(s), {2:N2} MiB, {3} empty dir(s) in {4:N2}s ({5} locked)" -f `
            $Root, $res.DeletedFiles, ($res.DeletedBytes / 1MB), $res.RemovedDirs, $sw.Elapsed.TotalSeconds, $res.SkippedLocked)
    }
}

function Get-CleanupFiles {
    param([string]$Root, [string[]]$Patterns, [switch]$Recurse)
    if (-not (Test-Path -LiteralPath $Root)) { return }
    if (-not (Test-SafePath $Root)) { Write-Log "KEEP linked path: $Root"; return }
    $pending = New-Object 'System.Collections.Generic.Stack[string]'
    $pending.Push($Root)
    while ($pending.Count -gt 0) {
        $directory = $pending.Pop()
        if (-not (Test-SafePath $directory)) { continue }
        try { $items = @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop) }
        catch { Write-Log "KEEP unreadable directory: $directory"; continue }
        foreach ($item in $items) {
            if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
            if ($item.PSIsContainer) {
                if ($Recurse) { $pending.Push($item.FullName) }
            } else {
                # VM disks and swap files are never housekeeping targets.
                if ($item.Extension -match '^\.(vhdx?|avhdx?)$' -or $item.Name -like '*swap*') { continue }
                foreach ($pattern in $Patterns) {
                    if ($item.Name -like $pattern) { $item; break }
                }
            }
        }
    }
}

function Remove-CleanupFile {
    [CmdletBinding(SupportsShouldProcess = $true)]
    param([System.IO.FileInfo]$File, [datetime]$Cutoff, [switch]$Apply)
    $path = $File.FullName
    if (-not (Test-SafePath $path)) { return }
    $fresh = Get-Item -LiteralPath $path -Force -ErrorAction Stop
    if ($fresh.LastWriteTime -ge $Cutoff -or $fresh.CreationTime -ge $Cutoff) { return }
    if (-not $Apply) { Write-Log "PREVIEW eligible file: $path"; return }
    if (-not $PSCmdlet.ShouldProcess($path, 'Delete stale housekeeping file')) { return }
    $handle = $null
    try {
        # Deny concurrent read/write access. An open file causes this to fail safely.
        # Share Delete lets our own deletion complete while the handle stays open.
        $handle = [System.IO.File]::Open($path, [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read, [System.IO.FileShare]::Delete)
        if ([System.IO.File]::GetLastWriteTime($path) -ge $Cutoff -or
            [System.IO.File]::GetCreationTime($path) -ge $Cutoff) { return }
        $size = $handle.Length
        [System.IO.File]::Delete($path)
        $script:RemovedBytes += $size
        $script:RemovedFiles++
        Write-Log ("DELETED: {0} ({1} bytes, modified {2:yyyy-MM-dd})" -f $path, $size, $fresh.LastWriteTime)
    } catch { Write-Log "KEEP locked or inaccessible file: $path ($($_.Exception.Message))" }
    finally { if ($null -ne $handle) { $handle.Dispose() } }
}

function Invoke-FileGroup {
    param([string]$Root, [string[]]$Patterns, [datetime]$Cutoff,
        [switch]$Recurse, [switch]$KeepDiagnostics, [switch]$Apply)
    $files = @(Get-CleanupFiles -Root $Root -Patterns $Patterns -Recurse:$Recurse |
        Sort-Object LastWriteTime -Descending)
    if ($KeepDiagnostics) { $files = @($files | Select-Object -Skip $KeepNewest) }
    foreach ($file in $files) {
        try { Remove-CleanupFile -File $file -Cutoff $Cutoff -Apply:$Apply }
        catch { Write-Log "KEEP changed or inaccessible file: $($file.FullName)" }
    }
}

function Write-FreeSpace {
    param([string]$Label)
    $drive = Get-PSDrive -Name C -ErrorAction Stop
    $freeGB = [math]::Round($drive.Free / 1GB, 2)
    $warn = if ($freeGB -lt $LowSpaceGB) { " LOW SPACE (< $LowSpaceGB GB): reclaim WSL vhdx (fstrim in guest) and review caches" } else { '' }
    Write-Log ("C: free {0}: {1} GB{2}" -f $Label, $freeGB, $warn)
}

function Invoke-Cleanup {
    # Prevent overlaps between scheduled and manually launched copies.
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $mutex = New-Object System.Threading.Mutex($false, "Local\WSLDumpCleanup-$sid")
    $acquired = $false
    try {
        try { $acquired = $mutex.WaitOne(0) }
        catch [System.Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { Write-Host 'Another housekeeping run is active; skipping.'; return }
        $script:RemovedBytes = [long]0
        $script:RemovedFiles = 0
        $cutoff = (Get-Date).AddMinutes(-$OlderThanMinutes)
        # Process inspection failure stops cleanup, rather than assuming apps are closed.
        $processNames = @(Get-Process -ErrorAction Stop | Select-Object -ExpandProperty ProcessName)
        Write-Log "=== Windows housekeeping: Apply=$Apply; cutoff=$($cutoff.ToString('o')) ==="
        Invoke-FileGroup -Root (Join-Path $TempDirectory 'wsl-crashes') -Patterns 'wsl-crash-*.dmp' -Cutoff $cutoff -Recurse -KeepDiagnostics -Apply:$Apply
        Invoke-FileGroup -Root $TempDirectory -Patterns 'wsl-crash-*.dmp' -Cutoff $cutoff -KeepDiagnostics -Apply:$Apply
        Invoke-FileGroup -Root (Join-Path $env:LOCALAPPDATA 'CrashDumps') -Patterns '*.dmp' -Cutoff $cutoff -KeepDiagnostics -Apply:$Apply
        Invoke-FileGroup -Root (Join-Path $env:LOCALAPPDATA 'Google\Chrome\User Data\Crashpad\reports') -Patterns '*.dmp' -Cutoff $cutoff -KeepDiagnostics -Apply:$Apply
        Write-FreeSpace 'before'
        # Remote Desktop traces regrow every session, so they get a 1-day cutoff instead of the default.
        Invoke-FileGroup -Root (Join-Path $TempDirectory 'DiagOutputDir') -Patterns '*.etl' -Cutoff (Get-Date).AddDays(-1) -Recurse -Apply:$Apply

        if ($CleanDownloads) {
            # Installers and archives only; documents, media and folders are never touched.
            # Top level plus the 'Programs' subfolder. Creation time must also be old, so copied or moved files survive.
            $downloads = Join-Path $env:USERPROFILE 'Downloads'
            $downloadsCutoff = (Get-Date).AddDays(-$DownloadsOlderThanDays)
            $installerPatterns = @('*.exe', '*.msi', '*.msix', '*.msixbundle', '*.appx', '*.appxbundle', '*.deb', '*.rpm', '*.apk', '*.dmg')
            # Archives often hold project or work files, so they need their own opt-in.
            if ($IncludeArchives) {
                $installerPatterns += '*.iso', '*.zip', '*.7z', '*.rar', '*.tar', '*.gz', '*.tgz', '*.xz', '*.bz2'
            }
            Write-Log "Downloads: installers/archives older than $DownloadsOlderThanDays days (cutoff $($downloadsCutoff.ToString('o')))"
            Invoke-FileGroup -Root $downloads -Patterns $installerPatterns -Cutoff $downloadsCutoff -Apply:$Apply
            Invoke-FileGroup -Root (Join-Path $downloads 'Programs') -Patterns $installerPatterns -Cutoff $downloadsCutoff -Recurse -Apply:$Apply
        }
        # Only loose, old files of known temporary types; never recursively remove Temp directories.
        Invoke-FileGroup -Root $TempDirectory -Patterns '*.tmp', '*.temp', '*.log' -Cutoff $cutoff -Apply:$Apply

        $apps = @(
            @{ Name='VS Code staging'; Busy=@('Code', 'Code - Insiders', 'VSCodium'); Root=(Join-Path $env:USERPROFILE 'vscode-remote-wsl'); Sub=@(''); Patterns=@('*.tar.gz', '*.tgz', '*.zip'); Fast=$false },
            @{ Name='VS Code'; Busy=@('Code', 'Code - Insiders', 'VSCodium'); Root=(Join-Path $env:APPDATA 'Code'); Sub=@('Cache', 'CachedData', 'CachedExtensionVSIXs', 'logs'); Patterns=@('*'); Fast=$true },
            @{ Name='Antigravity'; Busy=@('Antigravity'); Root=(Join-Path $env:APPDATA 'Antigravity'); Sub=@('Cache', 'Code Cache', 'DawnCache', 'CachedData', 'logs'); Patterns=@('*'); Fast=$true },
            @{ Name='t3code'; Busy=@('t3code', 'T3 Code'); Root=(Join-Path $env:APPDATA 't3code'); Sub=@('Cache', 'Code Cache', 'DawnCache', 'logs'); Patterns=@('*'); Fast=$true },
            @{ Name='Zoom'; Busy=@('Zoom', 'ZoomInstaller', 'ZoomUpdate'); Root=(Join-Path $env:APPDATA 'Zoom'); Sub=@('tmp_bin', 'ZoomDownload'); Patterns=@('*.exe', '*.msi', '*.zip'); Fast=$false },
            @{ Name='Stremio'; Busy=@('stremio', 'stremio-server', 'node'); Root=(Join-Path $env:APPDATA 'stremio'); Sub=@('Cache', 'Code Cache'); Patterns=@('*'); Fast=$true },
            @{ Name='Notion'; Busy=@('Notion'); Root=(Join-Path $env:APPDATA 'Notion'); Sub=@('Cache', 'Code Cache', 'DawnCache'); Patterns=@('*'); Fast=$true },
            @{ Name='pnpm cache'; Busy=@('pnpm', 'node'); Root=(Join-Path $env:LOCALAPPDATA 'pnpm-cache'); Sub=@(''); Patterns=@('*'); Fast=$true },
            @{ Name='npm cache (Local)'; Busy=@('npm', 'node'); Root=(Join-Path $env:LOCALAPPDATA 'npm-cache'); Sub=@(''); Patterns=@('*'); Fast=$true },
            @{ Name='npm cache (Roaming)'; Busy=@('npm', 'node'); Root=(Join-Path $env:APPDATA 'npm-cache'); Sub=@(''); Patterns=@('*'); Fast=$true }
        )
        foreach ($app in $apps) {
            if (@($processNames | Where-Object { $app.Busy -contains $_ }).Count -gt 0) {
                Write-Log "KEEP $($app.Name) caches: app is running"; continue
            }
            foreach ($sub in $app.Sub) {
                $root = if ($sub) { Join-Path $app.Root $sub } else { $app.Root }
                if ($app.Fast) {
                    Invoke-FastCachePurge -Root $root -Cutoff $cutoff -Apply:$Apply
                } else {
                    Invoke-FileGroup -Root $root -Patterns $app.Patterns -Cutoff $cutoff -Recurse -Apply:$Apply
                }
            }
        }
        # Clean stale downloaded installers from all Electron *-updater directories (t3code-updater, antigravity-updater, notion-updater, vortex-updater, etc.).
        $updaterCutoff = (Get-Date).AddDays(-2)
        $updaterPatterns = @('*.exe', '*.msi', '*.nupkg', '*.zip', '*.blockmap')
        if (Test-Path -LiteralPath $env:LOCALAPPDATA) {
            foreach ($updaterDir in @(Get-ChildItem -LiteralPath $env:LOCALAPPDATA -Directory -Filter '*-updater' -Force -ErrorAction SilentlyContinue)) {
                if ($updaterDir.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
                Invoke-FileGroup -Root $updaterDir.FullName -Patterns $updaterPatterns -Cutoff $updaterCutoff -Apply:$Apply
                $pendingDir = Join-Path $updaterDir.FullName 'pending'
                if (Test-Path -LiteralPath $pendingDir) {
                    Invoke-FileGroup -Root $pendingDir -Patterns $updaterPatterns -Cutoff $updaterCutoff -Recurse -Apply:$Apply
                }
            }
        }
        # Browser caches only. Profile data (cookies, Login Data, Local Storage, IndexedDB) is never in this allowlist,
        # so logins survive. A browser that is running is skipped entirely.
        $browsers = @(
            @{ Name='Chrome'; Busy=@('chrome'); Root=(Join-Path $env:LOCALAPPDATA 'Google\Chrome\User Data') },
            @{ Name='Edge';   Busy=@('msedge'); Root=(Join-Path $env:LOCALAPPDATA 'Microsoft\Edge\User Data') },
            @{ Name='Brave';  Busy=@('brave');  Root=(Join-Path $env:LOCALAPPDATA 'BraveSoftware\Brave-Browser\User Data') }
        )
        # GPU/shader caches are deliberately excluded: clearing them only causes stutter while they rebuild.
        $browserCacheDirs = 'Cache', 'Code Cache', 'Service Worker\CacheStorage', 'Service Worker\ScriptCache'
        foreach ($browser in $browsers) {
            if (-not (Test-Path -LiteralPath $browser.Root)) { continue }
            if (@($processNames | Where-Object { $browser.Busy -contains $_ }).Count -gt 0) {
                Write-Log "KEEP $($browser.Name) caches: browser is running"; continue
            }
            $profiles = @(Get-ChildItem -LiteralPath $browser.Root -Directory -Force -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -eq 'Default' -or $_.Name -like 'Profile *' })
            foreach ($profileDir in $profiles) {
                foreach ($cacheDir in $browserCacheDirs) {
                    Invoke-FastCachePurge -Root (Join-Path $profileDir.FullName $cacheDir) -Cutoff $cutoff -Apply:$Apply
                }
            }
        }

        # Safe package-manager store/cache prunes when the respective tool is idle.
        $pnpmCmd = Get-Command 'pnpm' -ErrorAction SilentlyContinue
        if ($pnpmCmd) {
            if (@($processNames | Where-Object { @('pnpm', 'node') -contains $_ }).Count -gt 0) {
                Write-Log 'KEEP pnpm store: pnpm/node is running'
            } elseif (-not $Apply) {
                Write-Log 'PREVIEW package prune: pnpm store prune'
            } else {
                try {
                    Push-Location -LiteralPath $env:USERPROFILE
                    $prevEap = $ErrorActionPreference
                    $ErrorActionPreference = 'Continue'
                    try {
                        $out = (& $pnpmCmd.Source store prune 2>&1 | Out-String).Trim()
                        $code = $LASTEXITCODE
                    } finally {
                        $ErrorActionPreference = $prevEap
                        Pop-Location
                    }
                    if ($code -eq 0) {
                        Write-Log ("PRUNED pnpm store: " + ($out -replace "`r?`n", ' | '))
                    } else {
                        Write-Log ("KEEP pnpm store: exit $code (" + ($out -replace "`r?`n", ' | ') + ")")
                    }
                } catch { Write-Log "KEEP pnpm store: prune failed ($($_.Exception.Message))" }
            }
        }
        $uvCmd = Get-Command 'uv' -ErrorAction SilentlyContinue
        if ($uvCmd) {
            if (@($processNames | Where-Object { $_ -eq 'uv' }).Count -gt 0) {
                Write-Log 'KEEP uv cache: uv is running'
            } elseif (-not $Apply) {
                Write-Log 'PREVIEW package prune: uv cache prune'
            } else {
                try {
                    Push-Location -LiteralPath $env:USERPROFILE
                    $prevEap = $ErrorActionPreference
                    $ErrorActionPreference = 'Continue'
                    try {
                        $out = (& $uvCmd.Source cache prune 2>&1 | Out-String).Trim()
                        $code = $LASTEXITCODE
                    } finally {
                        $ErrorActionPreference = $prevEap
                        Pop-Location
                    }
                    if ($code -eq 0) {
                        Write-Log ("PRUNED uv cache: " + ($out -replace "`r?`n", ' | '))
                    } else {
                        Write-Log ("KEEP uv cache: exit $code (" + ($out -replace "`r?`n", ' | ') + ")")
                    }
                } catch { Write-Log "KEEP uv cache: prune failed ($($_.Exception.Message))" }
            }
        }

        Write-FreeSpace 'after'
        Write-Log ("=== Finished: deleted {0} file(s), {1:N2} MiB. ===" -f $script:RemovedFiles, ($script:RemovedBytes / 1MB))
    } finally {
        if ($acquired) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function ConvertTo-XmlSafeText {
    param([Parameter(Mandatory)][string]$Text)
    return [System.Security.SecurityElement]::Escape($Text)
}

function Install-CleanupTask {
    if (-not $PSCommandPath) {
        throw "Run this script from a saved .ps1 file so it can install itself."
    }

    if (-not $PSCmdlet.ShouldProcess($TaskName, 'Install/update Windows housekeeping task')) { return }
    if (-not (Test-SafePath $InstallDirectory) -or -not (Test-SafePath $InstalledScript)) {
        throw 'Installation path contains a link/junction.'
    }
    New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        $taskBackup = Join-Path $InstallDirectory ("task.bak-$(Get-Date -Format 'yyyyMMdd-HHmmssfff').xml")
        Export-ScheduledTask -TaskName $TaskName | Set-Content -LiteralPath $taskBackup -Encoding Unicode
    }

    if ($PSCommandPath -and ($PSCommandPath -ne $InstalledScript)) {
        if (Test-Path -LiteralPath $InstalledScript) {
            $backup = "$InstalledScript.bak-$(Get-Date -Format 'yyyyMMdd-HHmmssfff')"
            Copy-Item -LiteralPath $InstalledScript -Destination $backup -ErrorAction Stop
        }
        Copy-Item -LiteralPath $PSCommandPath -Destination $InstalledScript -Force
    }

    foreach ($name in @($OldTaskName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
        }
    }

    $windowsIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $userSid = $windowsIdentity.User.Value
    $userName = $windowsIdentity.Name

    $powerShellPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $arguments = (
        '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass ' +
        '-File "{0}" -Mode Run -Apply -OlderThanMinutes {1} -KeepNewest {2}' -f `
        $InstalledScript, $OlderThanMinutes, $KeepNewest
    )
    if ($CleanDownloads) { $arguments += " -CleanDownloads -DownloadsOlderThanDays $DownloadsOlderThanDays" }
    if ($IncludeArchives) { $arguments += ' -IncludeArchives' }

    $xmlPowerShellPath = ConvertTo-XmlSafeText $powerShellPath
    $xmlArguments = ConvertTo-XmlSafeText $arguments
    $xmlUserSid = ConvertTo-XmlSafeText $userSid
    $xmlUserName = ConvertTo-XmlSafeText $userName
    $xmlAuthor = ConvertTo-XmlSafeText $userName

    $eventSubscription = @"
&lt;QueryList&gt;
  &lt;Query Id="0" Path="System"&gt;
    &lt;Select Path="System"&gt;
      *[System[
        (Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1)
        or
        (Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=107)
      ]]
    &lt;/Select&gt;
  &lt;/Query&gt;
&lt;/QueryList&gt;
"@

    $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>$xmlAuthor</Author>
    <Description>Conservative Windows-only housekeeping of stale files on logon or wake; preserves VM disks, recent crash evidence, and app data.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Delay>PT2M</Delay>
      <UserId>$xmlUserName</UserId>
    </LogonTrigger>
    <CalendarTrigger>
      <StartBoundary>2026-01-01T12:30:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Delay>PT2M</Delay>
      <Subscription>$eventSubscription</Subscription>
    </EventTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$xmlUserSid</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$xmlPowerShellPath</Command>
      <Arguments>$xmlArguments</Arguments>
    </Exec>
  </Actions>
</Task>
"@

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Xml $taskXml `
        -Force | Out-Null

    Write-Log "Installed/updated scheduled cleanup task with logon and wake triggers."
}

function Show-Status {
    Write-Host ""
    Write-Host "=== Windows Housekeeping Status ===" -ForegroundColor Cyan
    Write-Host "Installed script  : $InstalledScript"
    Write-Host "Log file          : $LogFile"

    Write-Host ""
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host "Scheduled task    : Installed" -ForegroundColor Green
        Write-Host "Task state        : $($task.State)"
        Write-Host "Last run          : $($info.LastRunTime)"
        Write-Host "Next run          : Event-triggered (Logon / Wake - 2 min delay)"
        Write-Host "Last result       : $($info.LastTaskResult)"
    } else {
        Write-Host "Scheduled task    : Not installed" -ForegroundColor Red
    }
}

function Uninstall-CleanupTask {
    if (-not $PSCmdlet.ShouldProcess($TaskName, 'Remove task and installed files')) { return }
    if (-not (Test-SafePath $InstallDirectory)) { throw 'Installation path contains a link/junction.' }
    foreach ($name in @($TaskName, $OldTaskName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "Removed scheduled task: $name"
        }
    }

    if (Test-Path -LiteralPath $InstallDirectory) {
        try {
            Remove-Item -LiteralPath $InstallDirectory -Recurse -Force
            Write-Host "Removed: $InstallDirectory"
        } catch {
            Write-Warning "Could not remove '$InstallDirectory'."
        }
    }
}

switch ($Mode) {
    "Install"   { Install-CleanupTask }
    "Run"       { Invoke-Cleanup }
    "Status"    { Show-Status }
    "Uninstall" { Uninstall-CleanupTask }
}
