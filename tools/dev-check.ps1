#Requires -Version 7.0
<#
============================================================
 PowerFocus 开发环境自检（dev-check）
 用法：pwsh -File E:\PowerFocus\tools\dev-check.ps1
       pwsh -File E:\PowerFocus\tools\dev-check.ps1 -Json
 退出码：0 = 通过（可含 WARN）；1 = 存在 FAIL
============================================================
#>
[CmdletBinding()]
param([switch]$Json)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Current = Get-Content -LiteralPath (Join-Path $Root 'versions\current.json') -Raw -Encoding utf8 | ConvertFrom-Json
$KernelRel = "versions\{0}" -f $Current.version
$KernelDir = Join-Path $Root $KernelRel
$items = [System.Collections.Generic.List[object]]::new()

function Add-Item {
    param([string]$Group, [string]$Name, [string]$Status, [string]$Detail)
    $items.Add([pscustomobject]@{ Group = $Group; Name = $Name; Status = $Status; Detail = $Detail })
}

. (Join-Path $PSScriptRoot 'env.ps1')

# ---------------- 一、工具链 ----------------
$psv = $PSVersionTable.PSVersion
Add-Item '工具链' 'pwsh' $(if ($psv.Major -ge 7) { 'PASS' } else { 'FAIL' }) "$psv（要求 7+，禁用 Windows PowerShell 5.1）"

$py = Get-DevPython
if ($py) {
    $pyv = (& $py --version 2>&1) -join ''
    Add-Item '工具链' 'python' 'PASS' "$pyv  @ $py"
} else {
    Add-Item '工具链' 'python' 'FAIL' '未找到仓库 .venv 或本机 Python 3.13+'
}
$shim = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($shim -and $shim -match 'sandbox_runtime') {
    Add-Item '工具链' 'python 别名' 'WARN' "PATH 上的 python 指向沙箱：$shim；脚本内请显式使用绝对路径"
} elseif ($shim) {
    Add-Item '工具链' 'python 别名' 'PASS' $shim
}

$nodeSys = 'C:\Program Files\nodejs\node.exe'
if (Test-Path $nodeSys) {
    Add-Item '工具链' 'node' 'PASS' "$((& $nodeSys --version) -join '') @ $nodeSys"
    $nodePath = (Get-Command node -ErrorAction SilentlyContinue).Source
    if ($nodePath -and $nodePath -match 'sandbox_runtime') {
        Add-Item '工具链' 'node 别名' 'WARN' "PATH 上的 node 指向沙箱（$(& node --version)）：$nodePath"
    }
} else {
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    Add-Item '工具链' 'node' $(if ($nodeCmd) { 'WARN' } else { 'FAIL' }) $(if ($nodeCmd) { "仅 PATH 版本 $(& node --version)，未见 C:\Program Files\nodejs" } else { '未安装（REA / MCP 生态需要）' })
}

$reaPkg = Join-Path $env:APPDATA 'npm\node_modules\rea-agents\package.json'
if (Test-Path $reaPkg) {
    $reaVer = (Get-Content $reaPkg -Raw -Encoding utf8 | ConvertFrom-Json).version
    Add-Item '工具链' 'rea（全局）' 'PASS' "$reaVer @ $env:APPDATA\npm\rea.cmd"
} else {
    Add-Item '工具链' 'rea（全局）' 'WARN' '未安装 rea-agents（MCP 将缺少 rea__ 工具）'
}
$reaPath = (Get-Command rea -ErrorAction SilentlyContinue).Source
if ($reaPath -and $reaPath -match 'sandbox_runtime') {
    Add-Item '工具链' 'rea 别名' 'WARN' "PATH 上的 rea 是沙箱版 $(& rea --version 2>$null)：$reaPath（MCP 的 _find_rea 会优先命中它）"
}

$git = (Get-Command git -ErrorAction SilentlyContinue)
Add-Item '工具链' 'git' $(if ($git) { 'PASS' } else { 'FAIL' }) $(if ($git) { (& git --version) } else { '未安装' })

. (Join-Path $PSScriptRoot 'Resolve-InferenceEngine.ps1')
try {
    $llama = Resolve-LlamaServerExe -Root $Root
    Add-Item '工具链' 'llama-server' 'PASS' $llama
} catch {
    Add-Item '工具链' 'llama-server' 'WARN' $_.Exception.Message
}

# ---------------- 二、关键文件 ----------------
$required = [ordered]@{
    'MCP 服务'      = 'mcp\powerfocus_mcp\server.py'
    '当前内核'      = Join-Path $KernelRel ("电脑算力调度中心_{0}.ps1" -f $Current.version)
    '根转发壳'      = '电脑算力调度中心.ps1'
    '模型注册表'    = Join-Path $KernelRel 'model-profiles.json'
    '模型档案模块'  = Join-Path $KernelRel 'lib\model-registry.ps1'
    '回滚模块'      = Join-Path $KernelRel 'lib\rollback.ps1'
    '规则引擎'      = Join-Path $KernelRel 'rules-engine.ps1'
    '模型路由器'    = 'tools\model-router.ps1'
    '控制台服务'    = 'product\v1.00\app\server.py'
    '控制台页面'    = 'product\v1.00\app\web\index.html'
    '开发环境配置'  = 'pyproject.toml'
    '开发日志'      = 'DEVELOPMENT_LOG.md'
    '测试入口'      = 'tests\run-tests.ps1'
    '规范文档'      = 'docs\DEVELOPING.md'
}
foreach ($k in $required.Keys) {
    $p = Join-Path $Root $required[$k]
    Add-Item '关键文件' $k $(if (Test-Path $p) { 'PASS' } else { 'FAIL' }) $required[$k]
}

# ---------------- 三、运行态 ----------------
foreach ($port in 8080, 8686, 18080) {
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) {
        $pname = (Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue).ProcessName
        Add-Item '运行态' "端口 $port" 'PASS' "监听中 PID=$($conn.OwningProcess) $pname"
    } else {
        Add-Item '运行态' "端口 $port" 'WARN' '未监听（推理服务未启动）'
    }
}

$hb3 = Join-Path $KernelDir 'v3_heartbeat.json'
if (Test-Path $hb3) {
    try {
        $h3 = Get-Content $hb3 -Raw -Encoding utf8 | ConvertFrom-Json
        $alive3 = $null -ne (Get-Process -Id $h3.pid -ErrorAction SilentlyContinue)
        $age3 = [math]::Round(((Get-Date) - (Get-Item $hb3).LastWriteTime).TotalSeconds, 0)
        Add-Item '运行态' '内核心跳' $(if ($alive3) { 'PASS' } else { 'WARN' }) "kernel=$($Current.version) pid=$($h3.pid) tick=$($h3.tick) bus=$($h3.cmd_bus) 心跳距今 ${age3}s"
    } catch {
        Add-Item '运行态' '内核心跳' 'WARN' "无法解析：$($_.Exception.Message)"
    }
} else {
    Add-Item '运行态' '内核心跳' 'WARN' "无心跳文件（$($Current.version) 未运行）"
}

# ---------------- 三之二、开发环境 ----------------
$venvPy = Join-Path $Root '.venv\Scripts\python.exe'
if (Test-Path $venvPy) {
    $ver = (& $venvPy --version 2>&1) -join ''
    $pkgs = (& $venvPy -c "import fastapi,uvicorn,pytest,httpx;print('fastapi='+fastapi.__version__,'uvicorn='+uvicorn.__version__,'pytest='+pytest.__version__)" 2>&1) -join ' '
    Add-Item '开发环境' '.venv' 'PASS' "$ver；$pkgs"
    $ruff = Test-Path (Join-Path $Root '.venv\Scripts\ruff.exe')
    Add-Item '开发环境' 'ruff' $(if ($ruff) { 'PASS' } else { 'WARN' }) $(if ($ruff) { '.venv\Scripts\ruff.exe' } else { '未安装（pip install ruff）' })
} else {
    Add-Item '开发环境' '.venv' 'WARN' '未创建（需 python -m venv .venv 后再装依赖）'
}

$lock = Join-Path $KernelDir '.v3.lock'
if (Test-Path $lock) {
    try {
        $fs = [System.IO.File]::Open($lock, 'Open', 'ReadWrite', 'None')
        $fs.Dispose()
        Add-Item '运行态' '内核单实例锁' 'PASS' '锁文件存在但无进程持有（陈旧文件，可忽略）'
    } catch {
        Add-Item '运行态' '内核单实例锁' 'WARN' "锁被独占占用：$($Current.version) 正在运行"
    }
} else {
    Add-Item '运行态' '内核单实例锁' 'PASS' '无锁，当前内核未占用'
}

$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) {
    try {
        $line = (& nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free --format=csv,noheader) -join ' '
        Add-Item '运行态' 'GPU' 'PASS' $line
    } catch {
        Add-Item '运行态' 'GPU' 'WARN' 'nvidia-smi 调用失败'
    }
} else {
    Add-Item '运行态' 'GPU' 'WARN' '无 nvidia-smi'
}

# ---------------- 四、版本控制 ----------------
if (Test-Path (Join-Path $Root '.git')) {
    $branch = (git -C $Root branch --show-current)
    $last = (git -C $Root log -1 --oneline 2>$null)
    $dirty = @(git -C $Root status --porcelain)
    Add-Item '版本控制' '仓库' 'PASS' "分支 $branch；最近提交：$(if ($last) { $last } else { '（空仓）' })"
    Add-Item '版本控制' '工作区' $(if ($dirty.Count -eq 0) { 'PASS' } else { 'WARN' }) "未提交改动 $($dirty.Count) 个文件"
    $leak = @(git -C $Root ls-files | Where-Object { $_ -match '(^|/)auth_token\.txt$|\.log$|(^|/)v[23]_heartbeat\.json$|(^|/)rules_state\.json$' })
    Add-Item '版本控制' '敏感/运行态入库' $(if ($leak.Count -eq 0) { 'PASS' } else { 'FAIL' }) $(if ($leak.Count -eq 0) { '无泄漏' } else { ($leak -join ', ') })
} else {
    Add-Item '版本控制' '仓库' 'FAIL' '未执行 git init'
}

# ---------------- 输出 ----------------
$fail = @($items | Where-Object Status -eq 'FAIL')
$warn = @($items | Where-Object Status -eq 'WARN')

if ($Json) {
    [pscustomobject]@{
        time   = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        root   = $Root
        pass   = @($items | Where-Object Status -eq 'PASS').Count
        warn   = $warn.Count
        fail   = $fail.Count
        items  = $items
    } | ConvertTo-Json -Depth 4
} else {
    $group = $null
    foreach ($i in $items) {
        if ($i.Group -ne $group) { $group = $i.Group; Write-Host ""; Write-Host "[$group]" -ForegroundColor Cyan }
        $color = switch ($i.Status) { 'PASS' { 'Green' } 'WARN' { 'Yellow' } default { 'Red' } }
        $tag = $i.Status.PadRight(4)
        Write-Host "  " -NoNewline
        Write-Host $tag -ForegroundColor $color -NoNewline
        Write-Host " $($i.Name.PadRight(16)) $($i.Detail)"
    }
    Write-Host ""
    Write-Host ("PASS {0} / WARN {1} / FAIL {2}" -f @($items | Where-Object Status -eq 'PASS').Count, $warn.Count, $fail.Count) -ForegroundColor $(if ($fail.Count) { 'Red' } else { 'Green' })
}

exit $(if ($fail.Count -gt 0) { 1 } else { 0 })
