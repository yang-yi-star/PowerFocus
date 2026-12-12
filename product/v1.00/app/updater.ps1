# PowerFocus 独立更新程序：主应用退出后替换 EXE，健康检查失败则恢复旧版。
# 本脚本先复制到 %LOCALAPPDATA%\PowerFocus\...\updates\jobs 再运行，避免 PyInstaller
# 临时解包目录随主进程退出而消失。任务参数只来自后端生成的 update-job.json。
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$JobPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:ShowUi = $env:POWERFOCUS_UPDATER_NO_UI -ne '1'
$script:Installed = [System.Collections.Generic.List[object]]::new()
$script:NewProcess = $null
$script:Form = $null
$script:StatusLabel = $null

function Write-UpdateLog {
    param([string]$Message)
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $script:Job.log_path -Value $line -Encoding utf8NoBOM
}

function Write-UpdateResult {
    param([hashtable]$Data)
    $path = [string]$script:Job.result_path
    $parent = Split-Path -Parent $path
    [void][System.IO.Directory]::CreateDirectory($parent)
    $temp = $path + '.tmp'
    $Data | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $temp -Encoding utf8NoBOM
    Move-Item -LiteralPath $temp -Destination $path -Force
}

function Show-UpdateProgress {
    if (-not $script:ShowUi) { return }
    try {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        [System.Windows.Forms.Application]::EnableVisualStyles()
        $form = [System.Windows.Forms.Form]::new()
        $form.Text = 'PowerFocus 更新程序'
        $form.ClientSize = [System.Drawing.Size]::new(460, 150)
        $form.StartPosition = 'CenterScreen'
        $form.FormBorderStyle = 'FixedDialog'
        $form.MaximizeBox = $false
        $form.MinimizeBox = $false
        $form.ControlBox = $false
        $label = [System.Windows.Forms.Label]::new()
        $label.AutoSize = $false
        $label.Size = [System.Drawing.Size]::new(420, 70)
        $label.Location = [System.Drawing.Point]::new(20, 20)
        $label.Font = [System.Drawing.Font]::new('Microsoft YaHei UI', 10)
        $label.Text = '正在校验更新包并备份当前版本…'
        $bar = [System.Windows.Forms.ProgressBar]::new()
        $bar.Style = 'Marquee'
        $bar.MarqueeAnimationSpeed = 25
        $bar.Size = [System.Drawing.Size]::new(420, 12)
        $bar.Location = [System.Drawing.Point]::new(20, 105)
        [void]$form.Controls.Add($label)
        [void]$form.Controls.Add($bar)
        $script:Form = $form
        $script:StatusLabel = $label
        $form.Show()
        $form.Refresh()
        [System.Windows.Forms.Application]::DoEvents()
    } catch {
        $script:Form = $null
        $script:StatusLabel = $null
    }
}

function Set-UpdateProgress {
    param([string]$Text)
    Write-UpdateLog $Text
    if ($script:StatusLabel) {
        $script:StatusLabel.Text = $Text
        $script:Form.Refresh()
        [System.Windows.Forms.Application]::DoEvents()
    }
}

function Close-UpdateProgress {
    if ($script:Form) {
        try { $script:Form.Close() } catch { }
        $script:Form = $null
        $script:StatusLabel = $null
    }
}

function Wait-AppExit {
    param([int]$ProcessId, [int]$TimeoutSeconds = 90)
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if (-not $process) { return }
        Start-Sleep -Milliseconds 500
    }
    throw '当前应用未在 90 秒内退出；未替换任何文件。'
}

function Assert-FileSha256 {
    param([string]$Path, [string]$Expected, [string]$Label)
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $Expected.ToLowerInvariant()) {
        throw "$Label SHA256 校验失败。"
    }
}

function Expand-CheckedPackage {
    param([string]$PackagePath, [string]$StageDir)
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::OpenRead($PackagePath)
    try {
        $allowed = @('update-manifest.json', 'PowerFocus.exe', 'VERSION.json', 'LICENSE',
            'THIRD_PARTY_NOTICES.md', 'SBOM.cdx.json')
        $seen = @{}
        foreach ($entry in $archive.Entries) {
            if (-not $entry.Name) { continue }
            $name = $entry.FullName
            if ($name.StartsWith('/') -or $name.StartsWith('\') -or $name.Contains('\') -or
                [System.IO.Path]::IsPathRooted($name) -or $seen.ContainsKey($name)) {
                throw '更新包含有重复或不安全路径。'
            }
            $parts = $name.Split('/')
            if ($parts -contains '..' -or $parts -contains '') {
                throw '更新包含有目录穿越路径。'
            }
            if ($name -notin $allowed -and -not $name.StartsWith('LICENSES/')) {
                throw "更新包含有未允许文件：$name"
            }
            $seen[$name] = $true
            $destination = Join-Path $StageDir $name
            [void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $destination))
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $destination, $true)
        }
        foreach ($required in $allowed) {
            if (-not (Test-Path -LiteralPath (Join-Path $StageDir $required) -PathType Leaf)) {
                throw "更新包缺少 $required。"
            }
        }
    } finally {
        $archive.Dispose()
    }
    $manifest = Get-Content -LiteralPath (Join-Path $StageDir 'update-manifest.json') -Raw -Encoding utf8 | ConvertFrom-Json
    $versionData = Get-Content -LiteralPath (Join-Path $StageDir 'VERSION.json') -Raw -Encoding utf8 | ConvertFrom-Json
    if ([int]$manifest.schema -ne 1 -or [string]$manifest.release -ne [string]$script:Job.release -or
        [string]$manifest.application -ne 'PowerFocus.exe' -or
        [string]$manifest.application_sha256 -ne [string]$script:Job.application_sha256) {
        throw '更新包清单与任务不一致。'
    }
    if ([string]$versionData.release -ne [string]$script:Job.release) {
        throw '更新包版本附件与任务不一致。'
    }
    Assert-FileSha256 -Path (Join-Path $StageDir 'PowerFocus.exe') -Expected $script:Job.application_sha256 -Label '包内应用'
}

function Install-ApplicationFile {
    param([string]$Source, [string]$Target, [string]$Backup)
    $targetDir = Split-Path -Parent $Target
    [void][System.IO.Directory]::CreateDirectory($targetDir)
    [void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $Backup))
    $temp = Join-Path $targetDir ('.pf-update-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    Copy-Item -LiteralPath $Source -Destination $temp -Force
    $hadOriginal = Test-Path -LiteralPath $Target -PathType Leaf
    if ($hadOriginal) {
        [System.IO.File]::Replace($temp, $Target, $Backup, $true)
    } else {
        Move-Item -LiteralPath $temp -Destination $Target
    }
    $script:Installed.Add([pscustomobject]@{
        Target = $Target
        Backup = $Backup
        HadOriginal = $hadOriginal
    })
}

function Start-AndTestApplication {
    param([string]$ExpectedRelease, [int]$TimeoutSeconds = 60)
    $process = Start-Process -FilePath $script:Job.target_exe -WorkingDirectory (Split-Path -Parent $script:Job.target_exe) -PassThru
    $script:NewProcess = $process
    Write-UpdateLog "已启动应用根进程 PID=$($process.Id)，等待版本 $ExpectedRelease。"
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $nextLog = [DateTime]::UtcNow
    $uri = 'http://127.0.0.1:{0}/api/health' -f [int]$script:Job.health_port
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($process.HasExited) {
            throw "应用根进程 PID=$($process.Id) 启动后提前退出，退出码 $($process.ExitCode)。"
        }
        $actual = '尚未响应'
        try {
            $health = Invoke-RestMethod -Uri $uri -TimeoutSec 2 -NoProxy
            $actual = [string]$health.version
            if ($actual -eq $ExpectedRelease) {
                return $process
            }
        } catch {
            $actual = '请求失败：' + $_.Exception.Message
            # 启动初期连接拒绝属正常，持续重试到明确上限。
        }
        if ([DateTime]::UtcNow -ge $nextLog) {
            Write-UpdateLog "健康检查：PID=$($process.Id)，期望=$ExpectedRelease，实际=$actual"
            $nextLog = [DateTime]::UtcNow.AddSeconds(10)
        }
        Start-Sleep -Milliseconds 750
        $process.Refresh()
    }
    throw "新应用未在 $TimeoutSeconds 秒内报告预期版本 $ExpectedRelease。"
}

function Stop-OwnedApplication {
    if (-not $script:NewProcess) { return }
    $ownedPid = [int]$script:NewProcess.Id
    try {
        $process = Get-Process -Id $ownedPid -ErrorAction SilentlyContinue
        if ($process) {
            [void]$process.CloseMainWindow()
            [void]$process.WaitForExit(2000)
        }
        # PyInstaller onefile 是 bootloader 父进程 + Python 子进程。只停外层会留下
        # 子进程继续占用端口和 EXE；仅对本轮 Start-Process 返回的根 PID 整树收尾。
        $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
        if (Get-Process -Id $ownedPid -ErrorAction SilentlyContinue) {
            & $taskkill /PID $ownedPid /T /F *> $null
            if ($LASTEXITCODE -ne 0) { throw "taskkill 进程树退出码 $LASTEXITCODE" }
        } else {
            # 外层已先退出时，子进程的 ParentProcessId 仍可用于识别本轮遗留实例。
            $children = Get-CimInstance Win32_Process -Filter "ParentProcessId=$ownedPid" -ErrorAction SilentlyContinue |
                Where-Object { $_.ExecutablePath -eq [string]$script:Job.target_exe }
            foreach ($child in $children) {
                & $taskkill /PID $child.ProcessId /T /F *> $null
            }
        }
    } catch {
        Write-UpdateLog "停止本轮新启动的应用时发生错误：$($_.Exception.Message)"
    } finally {
        $script:NewProcess = $null
    }
}

function Restore-PreviousVersion {
    $errors = @()
    for ($index = $script:Installed.Count - 1; $index -ge 0; $index--) {
        $item = $script:Installed[$index]
        try {
            if ($item.HadOriginal -and (Test-Path -LiteralPath $item.Backup -PathType Leaf)) {
                Copy-Item -LiteralPath $item.Backup -Destination $item.Target -Force
            } elseif (-not $item.HadOriginal -and (Test-Path -LiteralPath $item.Target -PathType Leaf)) {
                Remove-Item -LiteralPath $item.Target -Force
            }
        } catch {
            $errors += $_.Exception.Message
        }
    }
    if ($errors.Count) {
        throw ('旧版文件恢复失败：' + ($errors -join '；'))
    }
    $script:Installed.Clear()
}

$script:Job = $null
try {
    $script:Job = Get-Content -LiteralPath $JobPath -Raw -Encoding utf8 | ConvertFrom-Json
    if ([int]$script:Job.schema -ne 1) { throw '更新任务 schema 不受支持。' }
    [void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $script:Job.log_path))
    Show-UpdateProgress
    Set-UpdateProgress "正在复验 $($script:Job.release) 更新包…"
    Assert-FileSha256 -Path $script:Job.package_path -Expected $script:Job.package_sha256 -Label '更新包'

    $workDir = Split-Path -Parent $JobPath
    $stageDir = Join-Path $workDir 'staged'
    [void][System.IO.Directory]::CreateDirectory($stageDir)
    Expand-CheckedPackage -PackagePath $script:Job.package_path -StageDir $stageDir

    Set-UpdateProgress '更新包已通过校验，正在等待当前应用退出…'
    Wait-AppExit -ProcessId ([int]$script:Job.app_pid)

    Set-UpdateProgress '正在备份旧版并安装新版本…'
    $target = [string]$script:Job.target_exe
    $backup = [string]$script:Job.backup_dir
    Install-ApplicationFile -Source (Join-Path $stageDir 'PowerFocus.exe') -Target $target -Backup (Join-Path $backup 'PowerFocus.exe')
    Assert-FileSha256 -Path $target -Expected $script:Job.application_sha256 -Label '已安装应用'

    foreach ($name in @('VERSION.json', 'LICENSE', 'THIRD_PARTY_NOTICES.md', 'SBOM.cdx.json')) {
        $targetFile = Join-Path (Split-Path -Parent $target) $name
        Install-ApplicationFile -Source (Join-Path $stageDir $name) -Target $targetFile -Backup (Join-Path $backup $name)
    }
    $licenseStage = Join-Path $stageDir 'LICENSES'
    if (Test-Path -LiteralPath $licenseStage -PathType Container) {
        foreach ($source in Get-ChildItem -LiteralPath $licenseStage -File -Recurse) {
            $relative = [System.IO.Path]::GetRelativePath($licenseStage, $source.FullName)
            Install-ApplicationFile -Source $source.FullName -Target (Join-Path (Join-Path (Split-Path -Parent $target) 'LICENSES') $relative) -Backup (Join-Path (Join-Path $backup 'LICENSES') $relative)
        }
    }

    Set-UpdateProgress '安装完成，正在启动新应用并检查版本…'
    [void](Start-AndTestApplication -ExpectedRelease ([string]$script:Job.release))
    $newApp = $script:NewProcess
    Write-UpdateResult -Data @{
        schema = 1
        success = $true
        updated = $true
        application_pid = $newApp.Id
        release = [string]$script:Job.release
        previous_release = [string]$script:Job.current_release
        backup_dir = $backup
        finished_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    Set-UpdateProgress '更新成功，新版本已经启动。'
    $script:NewProcess = $null
    try { Remove-Item -LiteralPath $stageDir -Recurse -Force } catch { Write-UpdateLog '暂存目录稍后由下次更新清理。' }
} catch {
    $updateError = $_.Exception.Message
    if ($script:Job) {
        try { Write-UpdateLog "更新失败：$updateError" } catch { }
        Stop-OwnedApplication
        $rolledBack = $false
        $rollbackError = ''
        $rollbackHealthy = $false
        $rollbackApp = $null
        try {
            Restore-PreviousVersion
            $rolledBack = $true
            if (Test-Path -LiteralPath $script:Job.target_exe -PathType Leaf) {
                Set-UpdateProgress '已恢复旧版，正在重新启动…'
                [void](Start-AndTestApplication -ExpectedRelease ([string]$script:Job.current_release))
                $rollbackHealthy = $true
                $rollbackApp = $script:NewProcess
                $script:NewProcess = $null
            }
        } catch {
            $rollbackError = $_.Exception.Message
            try { Write-UpdateLog "回滚异常：$rollbackError" } catch { }
        }
        try {
            Write-UpdateResult -Data @{
                schema = 1
                success = $false
                updated = $false
                release = [string]$script:Job.release
                previous_release = [string]$script:Job.current_release
                error = $updateError
                rolled_back = $rolledBack
                rollback_healthy = $rollbackHealthy
                rollback_application_pid = $(if ($rollbackApp) { $rollbackApp.Id } else { 0 })
                rollback_error = $rollbackError
                backup_dir = [string]$script:Job.backup_dir
                finished_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
            }
        } catch { }
        Close-UpdateProgress
        if ($script:ShowUi) {
            try {
                Add-Type -AssemblyName System.Windows.Forms
                $message = if ($rolledBack -and $rollbackHealthy) {
                    "更新失败，旧版已恢复并重新启动。`n`n原因：$updateError"
                } else {
                    "更新失败，旧版恢复未完成。请保留备份目录并查看更新日志。`n`n原因：$updateError`n$rollbackError"
                }
                [void][System.Windows.Forms.MessageBox]::Show($message, 'PowerFocus 更新程序',
                    [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error)
            } catch { }
        }
    }
    exit 1
} finally {
    Close-UpdateProgress
}

exit 0
