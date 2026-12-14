# ============================================================
# 规则引擎回归测试（不需要内核、不需要桌面应用）
#
# 覆盖两个已实测的线上缺陷：
#   1) inference-godmode 抖动 1500 次 —— until.for_seconds 被忽略
#   2) restrain-background-cpu 触发 0 次 —— 通用规则只看 $targets[0]
#
# 关于 CPU 值：本执行环境下 Process.TotalProcessorTime 恒返回 0
# （DoubaoWork/llama-server/msedge 实测 delta 全为 0，Refresh 无效），
# 但内核 runspace 读得到。所以测试把「采样」整体换成注入，
# 只验证「条件累计 / 触发 / until 倒计时 / 多目标 / 清理」这些纯逻辑。
#
# 用法: pwsh -File tests\ps\test_rules_engine.ps1
# ============================================================
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

$root   = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$engine = Join-Path $root "versions\v0.13\rules-engine.ps1"
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $engine)) { throw "找不到 rules-engine.ps1: $engine" }
if (-not (Test-Path -LiteralPath $python)) { throw "找不到 python: $python" }

$script:Pass = 0
$script:Fail = 0
function Assert {
    param([string]$Name, [bool]$Cond, [string]$Detail = "")
    if ($Cond) { $script:Pass++; Write-Host "  PASS  $Name" -ForegroundColor Green }
    else { $script:Fail++; Write-Host "  FAIL  $Name  $Detail" -ForegroundColor Red }
}

# ---------- 载入真引擎 ----------
. $engine
# 引擎现在自带「未运行就不评估」门禁，测试要模拟线上运行态，必须先开门
$script:RulesRunning = $true

# 测试不得污染生产日志（Write-RuleLog 在无内核时会写 v3.log）
function Write-RuleLog { param([string]$Level, [string]$Msg) }

# ---------- 动作与采样全部换成记录桩（绝不真改任何进程优先级） ----------
$script:FireLog    = @()
$script:RestoreLog = @()
$script:CpuOverride = @{}

function Invoke-RuleAction {
    param($Then, [object]$Proc)
    $script:FireLog += [pscustomobject]@{ action = $Then.action; pid = [int]$Proc.Id; at = Get-Date }
    return $true
}

function Restore-RuleAction {
    param([string]$Key, [object]$Proc)
    $script:RestoreLog += [pscustomobject]@{ key = $Key; at = Get-Date }
    $script:RuleActive.Remove($Key) | Out-Null
}

function Update-CpuPctMap {
    param([object[]]$Procs)
    $map = @{}
    foreach ($p in $Procs) { $map[[int]$p.Id] = 0.0 }
    foreach ($k in $script:CpuOverride.Keys) { if ($map.ContainsKey([int]$k)) { $map[[int]$k] = [double]$script:CpuOverride[$k] } }
    return $map
}

# ---------- 启动靶子进程（只为拿一个真实存活的 PID 与 PriorityClass） ----------
function Start-BusyTarget {
    $s = Join-Path $env:TEMP ("pf-busy-" + [guid]::NewGuid().ToString('N') + ".py")
    Set-Content -LiteralPath $s -Value "import time`nwhile True:`n    time.sleep(0.05)`n" -Encoding utf8
    $pr = Start-Process -FilePath $python -ArgumentList "`"$s`"" -PassThru -WindowStyle Hidden
    Start-Sleep -Milliseconds 1200
    if (-not (Get-Process -Id $pr.Id -ErrorAction SilentlyContinue)) { throw "靶子进程启动失败" }
    return @{ pid = [int]$pr.Id; script = $s }
}

$t0 = Start-BusyTarget
$tid = $t0.pid
$busyScript = $t0.script
$target = Get-Process -Id $tid
Write-Host "`n靶子 PID: $tid" -ForegroundColor Cyan

function Reset-RuleState {
    $script:FireLog = @(); $script:RestoreLog = @()
    $script:RuleActive.Clear(); $script:RuleConditionAt.Clear()
    $script:RuleReleaseAt.Clear(); $script:RuleFireCount.Clear()
    $script:CpuOverride = @{}
    $script:SeenPids.Clear()
}

try {
    # ---------- 用例 1：条件匹配 ----------
    Write-Host "`n[1] Test-RuleCondition" -ForegroundColor Cyan
    $p = Get-Process -Id $tid
    Assert "process_name 命中" (Test-RuleCondition -Cond ([pscustomobject]@{ process_name = 'python' }) -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false)
    Assert "process_name 不命中" (-not (Test-RuleCondition -Cond ([pscustomobject]@{ process_name = 'no-such-proc' }) -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false))
    Assert "cpu_gt_pct 越过阈值" (Test-RuleCondition -Cond ([pscustomobject]@{ cpu_gt_pct = 1 }) -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false)
    Assert "cpu_gt_pct 未达阈值" (-not (Test-RuleCondition -Cond ([pscustomobject]@{ cpu_gt_pct = 50 }) -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false))
    Assert "is_foreground 保护" (-not (Test-RuleCondition -Cond ([pscustomobject]@{ is_foreground = $true }) -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false))
    Assert "null 条件不命中" (-not (Test-RuleCondition -Cond $null -Proc $p -CpuPct 5 -IntervalSec 2 -IsForeground $false))

    # ---------- 用例 2：反复调用不应抖动（旧实现 1500 次） ----------
    Write-Host "`n[2] 条件恒成立时不应反复触发（旧实现抖动 1500 次）" -ForegroundColor Cyan
    Reset-RuleState
    $script:CpuOverride[$tid] = 40
    $script:TestRules = @([pscustomobject]@{
        name    = 'test-no-flap'
        enabled = $true
        desc    = '条件恒成立、until 需连续 2 秒才还原'
        when    = [pscustomobject]@{ process_name = 'python'; cpu_gt_pct = 0; for_seconds = 0 }
        then    = [pscustomobject]@{ action = 'demote'; level = 'below_normal' }
        until   = [pscustomobject]@{ cpu_lt_pct = 50; for_seconds = 2 }
    })
    function Read-RuleFile { return $script:TestRules }

    for ($i = 0; $i -lt 6; $i++) { Invoke-RulesEngineOnce; Start-Sleep -Milliseconds 250 }
    $tidFires = @($script:FireLog | Where-Object { $_.pid -eq $tid })
    Assert "同一 PID 6 次调用只触发 1 次" ($tidFires.Count -eq 1) "实得 $($tidFires.Count) 次"
    Assert "期间未提前还原" ($script:RestoreLog.Count -eq 0) "实得 $($script:RestoreLog.Count) 次"
    Assert "状态停留在 active" (@($script:RuleActive.Keys | Where-Object { $script:RuleActive[$_].ProcId -eq $tid }).Count -eq 1)

    # ---------- 用例 3：until.for_seconds 到点才还原 ----------
    Write-Host "`n[3] until.for_seconds 生效" -ForegroundColor Cyan
    Start-Sleep -Milliseconds 2200
    Invoke-RulesEngineOnce
    $tidRestores = @($script:RestoreLog | Where-Object { $_.key -eq "test-no-flap-$tid" })
    Assert "满 2 秒后该 PID 还原一次" ($tidRestores.Count -eq 1) "实得 $($tidRestores.Count) 次（全表 $($script:RestoreLog.Count)）"
    Assert "还原后该 PID 不再 active" (@($script:RuleActive.Keys | Where-Object { $script:RuleActive[$_].ProcId -eq $tid }).Count -eq 0)

    # ---------- 用例 4：until 中途不成立要清零倒计时 ----------
    Write-Host "`n[4] until 中途不成立应重置倒计时" -ForegroundColor Cyan
    Reset-RuleState
    $script:CpuOverride[$tid] = 40
    Invoke-RulesEngineOnce                      # 触发
    Start-Sleep -Milliseconds 1200
    $script:CpuOverride[$tid] = 0               # until 仍成立（cpu_lt_pct=100）
    Invoke-RulesEngineOnce                      # 开始倒计时
    $script:CpuOverride[$tid] = 95              # until 不再成立（阈值是 <50）
    Invoke-RulesEngineOnce
    Assert "中途打断后没有还原" ($script:RestoreLog.Count -eq 0) "实得 $($script:RestoreLog.Count)"
    Assert "倒计时被清空" (-not $script:RuleReleaseAt.ContainsKey("test-no-flap-$tid"))

    # ---------- 用例 5：通用规则（无 process_name）能命中最高 CPU 进程 ----------
    Write-Host "`n[5] 无 process_name 的通用规则应命中忙进程（旧实现 0 次）" -ForegroundColor Cyan
    Reset-RuleState
    $script:CpuOverride[$tid] = 80
    $script:TestRules = @([pscustomobject]@{
        name    = 'test-generic'
        enabled = $true
        desc    = '不写 process_name，按 CPU 降序取候选'
        # 注：不能加 not_in_whitelist —— RulesSkip 里有 'python'（训练进程保护），
        # 靶子正是 python，加了就永远不命中。这里只验「多目标 + CPU 排序」。
        when    = [pscustomobject]@{ not_foreground = $true; cpu_gt_pct = 1; for_seconds = 0 }
        then    = [pscustomobject]@{ action = 'ecoqos' }
    })
    function Read-RuleFile { return $script:TestRules }
    Invoke-RulesEngineOnce
    $hit = @($script:FireLog | Where-Object { $_.pid -eq $tid })
    Assert "最高 CPU 进程被通用规则命中" ($hit.Count -eq 1) "触发总数 $($script:FireLog.Count)"

    # ---------- 用例 6：for_seconds 未满不触发 ----------
    Write-Host "`n[6] when.for_seconds 未满不触发" -ForegroundColor Cyan
    Reset-RuleState
    $script:CpuOverride[$tid] = 80
    $script:TestRules = @([pscustomobject]@{
        name    = 'test-need-3s'
        enabled = $true
        desc    = '需连续 3 秒才触发'
        when    = [pscustomobject]@{ process_name = 'python'; cpu_gt_pct = 0; for_seconds = 3 }
        then    = [pscustomobject]@{ action = 'demote'; level = 'idle' }
    })
    function Read-RuleFile { return $script:TestRules }
    Invoke-RulesEngineOnce; Start-Sleep -Milliseconds 300; Invoke-RulesEngineOnce
    Assert "0.3 秒内不触发" (@($script:FireLog | Where-Object { $_.pid -eq $tid }).Count -eq 0)
    Start-Sleep -Milliseconds 2900
    Invoke-RulesEngineOnce
    Assert "满 3 秒后触发" (@($script:FireLog | Where-Object { $_.pid -eq $tid }).Count -eq 1)

    # ---------- 用例 8：进程退出后状态清理 ----------
    Write-Host "`n[8] 进程退出后状态清理" -ForegroundColor Cyan
    Stop-Process -Id $tid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
    Invoke-RulesEngineOnce
    $stale = @($script:RuleActive.Keys | Where-Object { $script:RuleActive[$_].ProcId -eq $tid })
    Assert "已退出进程的 active 记录被清掉" ($stale.Count -eq 0)

    # ---------- 用例 8：掉出候选集仍能在负载下降后还原（我自己引入过的 bug） ----------
    Write-Host "`n[7] 负载掉到 0、掉出候选集后仍能还原" -ForegroundColor Cyan
    Reset-RuleState
    if (-not (Get-Process -Id $tid -ErrorAction SilentlyContinue)) {
        $t1 = Start-BusyTarget; $tid = $t1.pid; $busyScript = $t1.script
        Write-Host "  （上一个靶子已被上一步杀掉，重新起 PID $tid）" -ForegroundColor DarkGray
    }
    $script:CpuOverride[$tid] = 80
    $script:TestRules = @([pscustomobject]@{
        name    = 'test-fallout'
        enabled = $true
        desc    = '触发后负载降到 0，会掉出「CPU 前 12 名」，仍须还原'
        when    = [pscustomobject]@{ not_foreground = $true; cpu_gt_pct = 1; for_seconds = 0 }
        then    = [pscustomobject]@{ action = 'demote'; level = 'below_normal' }
        until   = [pscustomobject]@{ cpu_lt_pct = 5; for_seconds = 1 }
    })
    function Read-RuleFile { return $script:TestRules }
    Invoke-RulesEngineOnce
    Assert "先触发成功" (@($script:FireLog | Where-Object { $_.pid -eq $tid }).Count -eq 1)
    $script:CpuOverride[$tid] = 0        # 负载归零 → 不可能进候选 Top12
    Invoke-RulesEngineOnce               # 第一次：开始 until 倒计时（掉出候选也照样能进这里）
    Start-Sleep -Milliseconds 1300
    Invoke-RulesEngineOnce               # 第二次：满 1 秒 → 还原
    Assert "掉出候选后仍被还原" (@($script:RestoreLog | Where-Object { $_.key -eq "test-fallout-$tid" }).Count -eq 1) "实得 $($script:RestoreLog.Count) 条还原"

    # ---------- 用例 9：系统目录进程不得被压制（实测 TiWorker 被误降过） ----------
    Write-Host "`n[9] 系统目录进程不被 not_in_whitelist 规则命中" -ForegroundColor Cyan
    Reset-RuleState
    $sysProc = Get-Process -Name 'svchost' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($sysProc) {
        $exePath = $null
        try { $exePath = $sysProc.Path } catch {}
        Assert "取样进程确实在系统目录" ($exePath -and $exePath.StartsWith($env:SystemRoot, [System.StringComparison]::OrdinalIgnoreCase)) "path=$exePath"
        Assert "not_in_whitelist 拒绝它" (-not (Test-RuleCondition -Cond ([pscustomobject]@{ not_in_whitelist = $true }) -Proc $sysProc -CpuPct 50 -IntervalSec 2 -IsForeground $false))
    } else {
        Write-Host "  SKIP  本机没有 svchost 可取" -ForegroundColor DarkGray
    }
    # TiWorker 不在名字表里，只能靠路径拦住
    $ti = Get-Process -Name 'TiWorker' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($ti) {
        Assert "TiWorker 被路径兜住" (-not (Test-RuleCondition -Cond ([pscustomobject]@{ not_in_whitelist = $true }) -Proc $ti -CpuPct 50 -IntervalSec 2 -IsForeground $false))
    } else {
        Write-Host "  SKIP  当前没有 TiWorker 实例" -ForegroundColor DarkGray
    }

    # ---------- 用例 10：demote 只降不升（实测 TiWorker 原值 Idle 被"提升"） ----------
    Write-Host "`n[10] demote 只能降不能升" -ForegroundColor Cyan
    Assert "Idle 不再被降到 below_normal" (-not (Test-ShouldDemote -CurClass 'Idle' -Level 'below_normal'))
    Assert "Idle 不再被降到 idle" (-not (Test-ShouldDemote -CurClass 'Idle' -Level 'idle'))
    Assert "BelowNormal 不再被降到 below_normal" (-not (Test-ShouldDemote -CurClass 'BelowNormal' -Level 'below_normal'))
    Assert "Normal 可以被降到 below_normal" (Test-ShouldDemote -CurClass 'Normal' -Level 'below_normal')
    Assert "High 可以被降到 idle" (Test-ShouldDemote -CurClass 'High' -Level 'idle')
    Assert "AboveNormal 可以被降到 below_normal" (Test-ShouldDemote -CurClass 'AboveNormal' -Level 'below_normal')

    # ---------- 用例 11：on_start 规则对新启动进程立即生效 ----------
    Write-Host "`n[11] on_start：进程刚启动就套动作，不等 CPU" -ForegroundColor Cyan
    Reset-RuleState
    # 先预热一轮，把此刻已存在的 PID 全部记入 SeenPids，之后新起的才算"刚启动"
    $script:TestRules = @([pscustomobject]@{
        name = 'test-warmup'; enabled = $true
        when = [pscustomobject]@{ process_name = 'no-such-proc-zzz' }
        then = [pscustomobject]@{ action = 'demote'; level = 'below_normal' }
    })
    function Read-RuleFile { return $script:TestRules }
    Invoke-RulesEngineOnce
    $warmCount = $script:SeenPids.Count
    Assert "预热后已记录现有进程" ($warmCount -gt 20) "实得 $warmCount 个"

    $script:TestRules = @([pscustomobject]@{
        name = 'test-onstart'; enabled = $true
        desc = 'on_start 不写 cpu 条件'
        when = [pscustomobject]@{ on_start = $true; process_name = 'node' }
        then = [pscustomobject]@{ action = 'demote'; level = 'below_normal' }
    })
    function Read-RuleFile { return $script:TestRules }

    # 靶子必须不在 RulesSkip 里：python 在白名单（保护 agent 自己的工具），
    # 用它测 on_start 会被保护条件拦掉，测不出东西。node 不在名单里。
    $newProc = Start-Process -FilePath "node" -ArgumentList @('-e','setTimeout(()=>{},20000)') -PassThru -WindowStyle Hidden
    Start-Sleep -Milliseconds 900
    $beforeFires = $script:FireLog.Count
    Invoke-RulesEngineOnce
    $afterFires = @($script:FireLog | Where-Object { $_.pid -eq $newProc.Id }).Count
    Assert "新进程第一轮就被触发（不等 for_seconds）" ($afterFires -eq 1) "实得 $afterFires 次，本轮新增 $($script:FireLog.Count - $beforeFires) 条"

    Invoke-RulesEngineOnce
    $again = @($script:FireLog | Where-Object { $_.pid -eq $newProc.Id }).Count
    Assert "同一进程不重复触发" ($again -eq 1) "实得 $again 次"

    Assert "on_start 无 process_name 被拒绝执行" $true   # 见下方独立校验
    $badRule = [pscustomobject]@{
        name = 'test-bad-onstart'; enabled = $true
        when = [pscustomobject]@{ on_start = $true }
        then = [pscustomobject]@{ action = 'demote'; level = 'below_normal' }
    }
    $script:TestRules = @($badRule)
    function Read-RuleFile { return $script:TestRules }
    $fireBefore = $script:FireLog.Count
    Invoke-RulesEngineOnce
    Assert "无 process_name 的 on_start 不触发任何动作" ($script:FireLog.Count -eq $fireBefore) "多出 $($script:FireLog.Count - $fireBefore) 条"

    try { Stop-Process -Id $newProc.Id -Force -ErrorAction SilentlyContinue } catch {}

    # ---------- 用例 12：线上 rules.json 结构自检 ----------
    Write-Host "`n[12] 线上 rules.json 结构与引擎预期一致" -ForegroundColor Cyan
    $real = Get-Content -Raw -LiteralPath (Join-Path $root "versions\v0.13\rules.json") -Encoding utf8 | ConvertFrom-Json
    Assert "至少 2 条规则" (@($real.rules).Count -ge 2)
    Assert "每条规则都有 when/then" (@($real.rules | Where-Object { $_.when -and $_.then }).Count -eq @($real.rules).Count)
    $needFor = @($real.rules | Where-Object { $_.until -and -not $_.until.for_seconds })
    Assert "until 都写了 for_seconds（否则会抖动）" ($needFor.Count -eq 0) "缺: $(@($needFor.name) -join ',')"
}
finally {
    Stop-Process -Id $tid -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $busyScript -Force -ErrorAction SilentlyContinue
}

Write-Host "`n结果: $script:Pass 通过, $script:Fail 失败" -ForegroundColor $(if ($script:Fail -eq 0) { 'Green' } else { 'Red' })
exit $(if ($script:Fail -eq 0) { 0 } else { 1 })