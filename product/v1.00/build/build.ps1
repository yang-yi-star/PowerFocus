# 电脑算力调度中心 v1.00 · 打包脚本
# 用途：在源码改动后重新生成单文件 exe。
# 依赖：项目 .venv 内已安装 pyinstaller / pywebview / psutil / fastapi / uvicorn / httpx
#   （路径一律由 $PSScriptRoot 推导，不再写死开发机的 E:\... ）
param(
    [switch]$Clean,
    [string]$ReleaseTag = ''
)

$ErrorActionPreference = 'Stop'
$Here = $PSScriptRoot
$Root = Split-Path $Here -Parent
$VersionFile = Join-Path $Root 'app\VERSION.json'
if (-not (Test-Path -LiteralPath $VersionFile)) { throw "缺少发布版本真源：$VersionFile" }
$VersionData = Get-Content -LiteralPath $VersionFile -Raw -Encoding utf8 | ConvertFrom-Json
if (-not $ReleaseTag) { $ReleaseTag = [string]$VersionData.release }
if ($ReleaseTag -notmatch '^v\d+\.\d+\.\d+$') { throw "ReleaseTag 必须是 vX.Y.Z：$ReleaseTag" }
if ([string]$VersionData.release -ne $ReleaseTag) {
    throw "构建 tag $ReleaseTag 与 app/VERSION.json $($VersionData.release) 不一致"
}
$McpVersionFile = Join-Path (Split-Path (Split-Path $Root -Parent) -Parent) 'mcp\VERSION.json'
$McpVersion = Get-Content -LiteralPath $McpVersionFile -Raw -Encoding utf8 | ConvertFrom-Json
if ([string]$McpVersion.target_app_version -ne $ReleaseTag.TrimStart('v')) {
    throw "MCP target_app_version=$($McpVersion.target_app_version) 与 $ReleaseTag 不一致"
}
# 2026-11-13：把 V0.10 自检/引擎模块与统一数据目录模块一起收进 exe，
# 让应用进程自己就能跑组件自检，不依赖外部源码目录或对话环境。
$Repo = Split-Path (Split-Path $Root -Parent) -Parent
# 打包严格跟随 versions\current.json；指针或目录异常时直接失败，
# 不再静默回退到旧内核组件，避免 EXE 与当前源码配置混用。
$CurrentJson = Join-Path $Repo 'versions\current.json'
if (-not (Test-Path -LiteralPath $CurrentJson)) { throw "缺少当前内核指针：$CurrentJson" }
$curVer = (Get-Content -LiteralPath $CurrentJson -Raw -Encoding UTF8 | ConvertFrom-Json).version
if (-not $curVer) { throw "versions/current.json 未声明 version" }
$ComponentDir = Join-Path $Repo "versions\$curVer"
if (-not (Test-Path -LiteralPath $ComponentDir -PathType Container)) {
    throw "当前内核组件目录不存在：$ComponentDir"
}
$RequiredComponents = @('dependency_bootstrap.py', 'kvrt_bundle.py', 'engine_adapters.py', 'security_scan.py')
if (-not (Test-Path -LiteralPath (Join-Path $Repo 'app_paths.py') -PathType Leaf)) {
    throw "缺少仓库根共享组件：app_paths.py"
}
foreach ($name in $RequiredComponents) {
    if (-not (Test-Path -LiteralPath (Join-Path $ComponentDir $name) -PathType Leaf)) {
        throw "当前内核缺少打包组件：$curVer\$name"
    }
}
Write-Host "打包用的组件目录: $ComponentDir"
$Py = Join-Path $Repo '.venv\Scripts\pyinstaller.exe'
if (-not (Test-Path -LiteralPath $Py)) {
    $cmd = Get-Command pyinstaller -ErrorAction SilentlyContinue
    if ($cmd) { $Py = $cmd.Source } else { throw "未找到 pyinstaller：请在本项目 .venv 中安装" }
}
# 2026-11-12 修复：给 exe 内嵌项目图标（此前一直用 PyInstaller 默认图标）
$Icon = Join-Path $Root 'app.ico'
# 2026-11-13（审计修复）：exe 显式内嵌 asInvoker UAC manifest（设计为普通权限运行，不要求管理员）。
# 依据：PyInstaller CLI 选项 --manifest（https://pyinstaller.org/en/stable/usage.html
# 「Add manifest FILE or XML to the exe」）；不使用 --uac-admin 即不请求提权。
$Manifest = Join-Path $Here 'app.manifest'

if (-not (Test-Path $Py)) { throw "未找到 pyinstaller：$Py" }
if (-not (Test-Path $Icon)) { throw "未找到图标：$Icon（由根目录 电脑算力调度中心.ico 复制而来）" }
if (-not (Test-Path $Manifest)) { throw "未找到 manifest：$Manifest（应为 build\app.manifest）" }

$webPath = Join-Path $Root 'app\web'
$updaterPath = Join-Path $Root 'app\updater.ps1'
if (-not (Test-Path -LiteralPath $webPath -PathType Container)) { throw "缺少前端资源目录：$webPath" }
if (-not (Test-Path -LiteralPath $updaterPath -PathType Leaf)) { throw "缺少独立更新程序：$updaterPath" }
# 2026-11-24（P1-1）：打包前按本机 .venv 重新生成第三方许可证包与 SBOM。
# 许可证是分发物的一部分，生成失败即拒绝打包，不允许“exe 有、附件没有”。
$VenvPy = Join-Path $Repo '.venv\Scripts\python.exe'
$LicenseGen = Join-Path $Repo 'tools\generate_license_bundle.py'
if (-not (Test-Path -LiteralPath $VenvPy)) { throw "未找到打包环境 Python：$VenvPy" }
if (-not (Test-Path -LiteralPath $LicenseGen)) { throw "未找到许可证生成器：$LicenseGen" }
Write-Host "生成第三方许可证包与 SBOM..."
& $VenvPy $LicenseGen
if ($LASTEXITCODE -ne 0) { throw "许可证包生成失败，退出码 $LASTEXITCODE；拒绝打包" }

# spec 是唯一 PyInstaller 构建定义：路径按 SPECPATH 推导，内核按 current.json 解析，
# 不把开发机 E:\PowerFocus 或固定旧内核重新写回公开仓库。
$SpecPath = Join-Path $Here '电脑算力调度中心.spec'
if (-not (Test-Path -LiteralPath $SpecPath -PathType Leaf)) { throw "缺少 portable PyInstaller spec：$SpecPath" }
$pyArgs = @(
    '--noconfirm',
    $(if ($Clean) { '--clean' } else { '--log-level=WARN' }),
    '--distpath', (Join-Path $Root 'dist'),
    '--workpath', (Join-Path $Root 'build\pyi'),
    $SpecPath
)

# 2026-11-14 修复：PyInstaller 会往 stderr 写 WARNING（如 webview.platforms.android 缺 android 模块），
# 在 $ErrorActionPreference='Stop' 下被 PowerShell 包成 NativeCommandError 并直接中断脚本，
# 导致打包在真正开始前就退出（exe 时间戳不变、日志为空）。
# 改为全部输出重定向到日志文件，只看退出码。
$ErrorActionPreference = 'Continue'
$packLog = Join-Path $Here 'pack-log.txt'
& $Py @pyArgs *> $packLog
$code = $LASTEXITCODE
$ErrorActionPreference = 'Stop'
if ($code -ne 0) { throw "打包失败，退出码 $code（详见 $packLog）" }

$out = Join-Path $Root 'dist\电脑算力调度中心.exe'
$Dist = Split-Path $out -Parent
# 2026-12-17：构建身份写进 VERSION.json。
# 目的：/api/health、/api/about、界面脚注与分发物能对上同一份身份，
# 避免 11-24 记的"同名 Release 四个 SHA256 互不相同 / 源码修了手上没变"。
# 取不到 git 信息时写空串与 null，不臆造、不阻断打包（离线构建仍可用）。
$GitCommit = ''
$GitSubject = ''
$GitDirty = $null
try {
    # 注意：PowerShell 中 `[string](& cmd)` 在命令无输出时得到 AutomationNull，
    # 直接 .Trim() 会抛 "You cannot call a method on a null-valued expression"。
    # 统一按"取行数组 → 过滤空行"处理，不依赖 [string] 转换。
    $commitLines = @(& git -C $Repo rev-parse --short HEAD 2>$null)
    $subjectLines = @(& git -C $Repo log -1 --format=%s 2>$null)
    # dirty 只表示"源码有未提交改动"。LICENSES/ 与 SBOM.cdx.json 是构建生成物，
    # 由生成器按 commit 时间复现，不计入 dirty——否则每轮打包都会自称脏。
    $porcelainLines = @(& git -C $Repo status --porcelain -- . ':(exclude)LICENSES' ':(exclude)SBOM.cdx.json' 2>$null)
    $GitCommit = (($commitLines | Where-Object { $_ }) -join ' ').Trim()
    $GitSubject = (($subjectLines | Where-Object { $_ }) -join ' ').Trim()
    $dirtyCount = ($porcelainLines | Where-Object { $_ -and "$_".Trim() } | Measure-Object).Count
    $GitDirty = [bool]($dirtyCount -gt 0)
} catch {
    Write-Host "警告：读取 git 身份失败（$($_.Exception.Message)），commit/subject/dirty 将留空"
}
$ExeSha = ''
if (Test-Path -LiteralPath $out) {
    $ExeSha = (Get-FileHash -LiteralPath $out -Algorithm SHA256).Hash.ToLowerInvariant()
}
$DistVersion = [ordered]@{
    release = $ReleaseTag
    product_slot = 'v1.00'
    kernel_version = $curVer
    built_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    commit = $GitCommit
    commit_subject = $GitSubject
    dirty = $GitDirty
    exe_sha256 = $ExeSha
}
$DistVersion | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $Dist 'VERSION.json') -Encoding utf8NoBOM
"构建身份：$ReleaseTag @ $GitCommit (dirty=$GitDirty) exe=$($ExeSha.Substring(0,[Math]::Min(12,$ExeSha.Length)))"
# 2026-11-24（P1-1）：把许可证附件复制到 dist，和 exe 一起分发。
$Attachments = @('LICENSE', 'THIRD_PARTY_NOTICES.md', 'SBOM.cdx.json')
foreach ($name in $Attachments) {
    $src = Join-Path $Repo $name
    if (-not (Test-Path -LiteralPath $src)) { throw "缺少许可证附件：$src" }
    Copy-Item -LiteralPath $src -Destination (Join-Path $Dist $name) -Force
}
$LicSrc = Join-Path $Repo 'LICENSES'
$LicDst = Join-Path $Dist 'LICENSES'
if (-not (Test-Path -LiteralPath $LicSrc)) { throw "缺少许可证目录：$LicSrc" }
if (Test-Path -LiteralPath $LicDst) {
    # dist 是生成物：整目录重建，避免上次构建的旧版本许可证残留。
    Remove-Item -LiteralPath $LicDst -Recurse -Force
}
New-Item -ItemType Directory -Path $LicDst -Force | Out-Null
Get-ChildItem -LiteralPath $LicSrc -File | Copy-Item -Destination $LicDst -Force
$licCount = (Get-ChildItem -LiteralPath $LicDst -File | Measure-Object).Count
"许可证附件已复制：LICENSE / THIRD_PARTY_NOTICES.md / SBOM.cdx.json / LICENSES（$licCount 个文件）"
# 自动更新不是单独下载一个裸 EXE：版本、许可证和 SBOM 必须同一包成套切换。
$UpdatePackageGen = Join-Path $Repo 'tools\build_update_package.py'
if (-not (Test-Path -LiteralPath $UpdatePackageGen -PathType Leaf)) { throw "缺少更新包生成器：$UpdatePackageGen" }
& $VenvPy $UpdatePackageGen --dist $Dist
if ($LASTEXITCODE -ne 0) { throw "自动更新包生成失败，退出码 $LASTEXITCODE" }
$UpdateZip = Join-Path $Dist "PowerFocus-$ReleaseTag-win-x64.zip"
if (-not (Test-Path -LiteralPath $UpdateZip -PathType Leaf)) { throw "自动更新包未生成：$UpdateZip" }
# 同一次构建生成 MCP ZIP，避免 dist 中主程序与 MCP 来自不同工作区快照。
$McpPackageGen = Join-Path $Repo 'tools\build_mcp_package.py'
if (-not (Test-Path -LiteralPath $McpPackageGen -PathType Leaf)) { throw "缺少 MCP 打包器：$McpPackageGen" }
& $VenvPy $McpPackageGen --output-dir $Dist
if ($LASTEXITCODE -ne 0) { throw "MCP ZIP 生成失败，退出码 $LASTEXITCODE" }
$McpZip = Join-Path $Dist "PowerFocus-MCP-$ReleaseTag.zip"
if (-not (Test-Path -LiteralPath $McpZip -PathType Leaf)) { throw "MCP ZIP 未生成：$McpZip" }
$ChecksumFiles = @($out, $UpdateZip, $McpZip) + @('VERSION.json', 'SBOM.cdx.json', 'LICENSE', 'THIRD_PARTY_NOTICES.md' | ForEach-Object { Join-Path $Dist $_ })
$ChecksumLines = foreach ($file in $ChecksumFiles) {
    $hash = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $(Split-Path -Leaf $file)"
}
$ChecksumLines | Set-Content -LiteralPath (Join-Path $Dist 'SHA256SUMS.txt') -Encoding utf8NoBOM
"打包完成：$out ($([math]::Round((Get-Item $out).Length/1MB,1)) MB)"
"自动更新包：$UpdateZip"
