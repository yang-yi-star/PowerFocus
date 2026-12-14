# ============================================================
# 电脑算力调度中心 v2 · 阶段四：规则引擎（rules-engine.ps1）
# 基于全网备料（Process Lasso ProBalance / Process Governor /
# Microsoft RulesEngine / Windows EcoQoS 官方 API）设计：
#   - 条件 → 动作 → 自动还原（ProBalance 临时调整范式）
#   - 前台进程保护（永不降级当前前台窗口的进程）
#   - EcoQoS 效率模式（官方功率节流 API，比手动改优先级更温和）
#   - CPU 亲和性绑核（SetProcessAffinityMask）
# 铁律：本文件可被 电脑算力调度中心_v2.ps1 dot-source 复用，
#       也可独立 dot-source 测试；不修改任何既有 v1 文件。
# 注意：参数一律用 $ProcId，禁止 $Pid/$pid（只读自动变量 $PID，
#       变量名不区分大小写，赋值即抛"无法覆盖变量 Pid"）。
# 用法: . E:\PowerFocus\rules-engine.ps1
#       Start-RulesEngine           # 2s 评估循环
#       Stop-RulesEngine            # 停止
#       Invoke-RulesEngineOnce      # 单次评估（测试用）
# ============================================================

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# ---------- Win32 入口（EcoQoS 功率节流 / CPU 亲和性 / 前台窗口） ----------
if (-not ("PowerFocus.RulesNative" -as [type])) {
Add-Type -Namespace PowerFocus -Name RulesNative -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern bool SetProcessAffinityMask(System.IntPtr hProcess, System.UIntPtr dwProcessAffinityMask, out System.UIntPtr lpSystemAffinityMask);

[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern System.IntPtr GetForegroundWindow();
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern uint GetWindowThreadProcessId(System.IntPtr hWnd, out uint lpdwProcessId);

[StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct PROCESS_POWER_THROTTLING_STATE {
    public uint Version;
    public uint ControlMask;
    public uint StateMask;
}
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern bool SetProcessInformation(System.IntPtr hProcess, int ProcessInformationClass, ref PROCESS_POWER_THROTTLING_STATE ProcessInformation, uint ProcessInformationSize);
'@
}

# ---------- 全局状态 ----------
$script:RulesRunning    = $false
$script:RuleFile        = Join-Path $PSScriptRoot "rules.json"
$script:RulesStateFile  = Join-Path $PSScriptRoot "rules_state.json"
$script:RulesLog        = Join-Path $PSScriptRoot "电脑算力调度中心_v3.log"
$script:CpuSamples      = @{}     # procId -> @{PrevTotal; PrevTime}
$script:RuleActive      = @{}     # ruleName-procId -> @{ProcId; Since; Rule; Prev}
$script:RuleConditionAt = @{}     # ruleName-procId -> 条件成立起始时间
$script:RuleReleaseAt   = @{}     # ruleName-procId -> until 条件成立起始时间（还原倒计时）
$script:RuleFireCount   = @{}     # ruleName -> 触发次数（进程内累计，用于诊断抖动）
$script:RulesLoadedAt   = $null   # 规则文件重读节流
$script:CachedRules     = $null
$script:SeenPids       = @{}     # procId -> 首次见到的时间；on_start 规则靠它识别"刚启动的进程"
$script:RulesSkip       = @('Idle','System','Registry','Memory Compression','csrss','dwm','explorer','winlogon','lsass','services','svchost','fontdrvhost','conhost','Taskmgr','RuntimeBroker','ShellExperienceHost','SearchHost','TextInputHost','StartMenuExperienceHost','pwsh','powershell','python','DoubaoWork','llama-server','WmiPrvSE','sihost','taskhostw','ctfmon','audiodg','smss','wininit','spoolsv','SecurityHealthService','MsMpEng','NisSrv','Secure System','SystemSettings','ApplicationFrameHost')

# ---------- 日志（优先复用调用方 v2 的 Write-Log，独立测试时自建） ----------
function Write-RuleLog {
    param([string]$Level, [string]$Msg)
    if (Get-Command Write-Log -ErrorAction SilentlyContinue) { Write-Log -Level $Level -Msg $Msg; return }
    try {
        $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -LiteralPath $script:RulesLog -Value "$ts [$Level] [rules] $Msg" -Encoding utf8
    } catch {}
}

# ---------- CPU% 采样（两次 TotalProcessorTime 差分，评估间隔为窗口） ----------
function Update-CpuPctMap {
    # 一次遍历算完全部进程的 CPU%，避免逐进程 Get-Process（350+ 次调用/2 秒太重）
    # 与逐规则重复采样（同一 PID 被多条规则各算一次 → 窗口混乱、数值忽大忽小）。
    param([object[]]$Procs)
    $now = Get-Date
    $cores = [Math]::Max(1, [int]$env:NUMBER_OF_PROCESSORS)
    $map = @{}
    $seen = @{}
    foreach ($p in $Procs) {
        $tp = $null
        try { $tp = $p.TotalProcessorTime.TotalSeconds } catch { continue }   # 受保护/已退出进程取不到
        if ($null -eq $tp) { continue }
        $seen[$p.Id] = $true
        $prev = $script:CpuSamples[$p.Id]
        $script:CpuSamples[$p.Id] = @{ PrevTotal = $tp; PrevTime = $now }
        if ($null -eq $prev) { $map[$p.Id] = 0.0; continue }
        $dTotal = $tp - $prev.PrevTotal
        $dTime = ($now - $prev.PrevTime).TotalSeconds
        if ($dTime -le 0 -or $dTotal -lt 0) { $map[$p.Id] = 0.0; continue }
        $map[$p.Id] = [Math]::Round(($dTotal / $dTime / $cores) * 100, 1)
    }
    # 清理已退出进程的采样，防止字典无限膨胀
    foreach ($k in @($script:CpuSamples.Keys)) {
        if (-not $seen.ContainsKey($k)) { $script:CpuSamples.Remove($k) | Out-Null }
    }
    return $map
}

function Get-CpuPct {
    param([int]$ProcId, [double]$IntervalSec)
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if (-not $p) { return $null }
    $now = Get-Date
    $prev = $script:CpuSamples[$ProcId]
    if ($null -eq $prev) {
        $script:CpuSamples[$ProcId] = @{ PrevTotal = $p.TotalProcessorTime.TotalSeconds; PrevTime = $now }
        return 0.0
    }
    $dTotal = $p.TotalProcessorTime.TotalSeconds - $prev.PrevTotal
    $dTime  = ($now - $prev.PrevTime).TotalSeconds
    $script:CpuSamples[$ProcId] = @{ PrevTotal = $p.TotalProcessorTime.TotalSeconds; PrevTime = $now }
    if ($dTime -le 0) { return 0.0 }
    $cores = [Math]::Max(1, $env:NUMBER_OF_PROCESSORS)
    # 差分秒数 ÷ 窗口秒数 ÷ 核数，得到单进程相对整机算力的百分比
    return [Math]::Round(($dTotal / $dTime / $cores) * 100, 1)
}

# ---------- 前台进程保护（ProBalance 原则：前台进程永不降级） ----------
function Get-ForegroundPid {
    $hwnd = [PowerFocus.RulesNative]::GetForegroundWindow()
    if ($hwnd -eq [IntPtr]::Zero) { return $null }
    $pidOut = 0
    [PowerFocus.RulesNative]::GetWindowThreadProcessId($hwnd, [ref]$pidOut) | Out-Null
    if ($pidOut -eq 0) { return $null }
    return $pidOut
}

# ---------- 读取规则（热更新：每分钟最多重读一次） ----------
function Read-RuleFile {
    if ($null -ne $script:RulesLoadedAt -and ((Get-Date) - $script:RulesLoadedAt).TotalSeconds -lt 60) {
        return $script:CachedRules
    }
    if (-not (Test-Path -LiteralPath $script:RuleFile)) {
        Write-RuleLog "WARN" "规则文件不存在: $script:RuleFile"
        return $null
    }
    try {
        $cfg = Get-Content -Raw -LiteralPath $script:RuleFile -Encoding utf8 | ConvertFrom-Json
        $script:CachedRules = $cfg.rules
        $script:RulesLoadedAt = Get-Date
        return $script:CachedRules
    } catch {
        Write-RuleLog "ERROR" "规则文件解析失败: $_"
        return $null
    }
}

# ---------- 优先级语义排序 / 只降不升判断 ----------
# Windows 枚举值大小与优先级次序无关（BELOW_NORMAL=16384 > NORMAL=32），
# 必须按语义排序，不能比数值。
function Get-Rank {
    param($Cls)
    switch ([string]$Cls) {
        'Idle' { return 0 }
        'BelowNormal' { return 1 }
        'Normal' { return 2 }
        'AboveNormal' { return 3 }
        'High' { return 4 }
        'RealTime' { return 5 }
        default { return -1 }
    }
}

function Test-ShouldDemote {
    # demote 只能降不能升。实测 TiWorker 原值就是 Idle（比 BelowNormal 更低），
    # 旧逻辑无条件设成 BelowNormal，等于把系统维护进程"提升"了，
    # 同时还会让还原逻辑记错基线。
    param($CurClass, [string]$Level)
    $tgt = if ($Level -eq 'idle') { 'Idle' } else { 'BelowNormal' }
    $cur = Get-Rank $CurClass
    $t = Get-Rank ([System.Diagnostics.ProcessPriorityClass]::$tgt)
    if ($t -eq -1) { return $false }
    if ($cur -eq -1) { return $true }   # 读不到当前值，退回原行为，由调用方 catch
    return $cur -gt $t
}

# ---------- 匹配条件 ----------
function Test-RuleCondition {
    param($Cond, [object]$Proc, [double]$CpuPct, [double]$IntervalSec, [bool]$IsForeground)
    if ($null -eq $Proc) { return $false }
    if ($null -eq $Cond) { return $false }
    if ($Cond.process_name -and $Proc.Name -notmatch $Cond.process_name) { return $false }
    if ($Cond.is_foreground -and -not $IsForeground) { return $false }
    if ($Cond.not_foreground -and $IsForeground) { return $false }
    if ($Cond.not_in_whitelist) {
        if ($Proc.Name -in $script:RulesSkip) { return $false }
        # 系统目录下的进程一律不动。
        # 名字表只能穷举已知的，实测漏掉了 TiWorker（Windows 更新组件）——
        # 它装更新时稳定吃 3% 以上，被规则降到 BelowNormal 会拖慢系统维护。
        # 所以按可执行文件路径兜底，比继续往名字表里加更可靠。
        $exe = $null
        try { $exe = [string]$Proc.Path } catch {}
        if ($exe -and $env:SystemRoot -and
            $exe.StartsWith($env:SystemRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $false
        }
    }
    if ($Cond.not_authorized) {
        try {
            $authPath = Join-Path $PSScriptRoot "authorized_apps.json"
            if (Test-Path -LiteralPath $authPath) {
                $auth = Get-Content -Raw -LiteralPath $authPath -Encoding utf8 | ConvertFrom-Json
                if ($auth.apps.name -contains $Proc.Name) { return $false }
            }
        } catch {}
    }
    if ($null -ne $Cond.cpu_gt_pct -and $CpuPct -lt [double]$Cond.cpu_gt_pct) { return $false }
    if ($null -ne $Cond.cpu_lt_pct -and $CpuPct -gt [double]$Cond.cpu_lt_pct) { return $false }
    if ($null -ne $Cond.mem_gt_mb -and $Proc.WorkingSet64/1MB -lt [double]$Cond.mem_gt_mb) { return $false }
    return $true
}

# ---------- 动作执行（纯执行，不管理 RuleActive 状态；原值由调用方记录） ----------
function Invoke-RuleAction {
    param($Then, [object]$Proc)
    $procId = $Proc.Id
    switch ($Then.action) {
        'focus' {
            $mode = if ($Then.mode) { $Then.mode } else { 'aggressive' }
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if (-not $p) { return $false }
            if ($mode -eq 'godmode') { $p.PriorityClass = 'High' } else { $p.PriorityClass = 'AboveNormal' }
            Write-RuleLog "INFO" "规则动作: focus $($Proc.Name)($procId) mode=$mode"
            return $true
        }
        'demote' {
            $level = if ($Then.level) { $Then.level } else { 'below_normal' }
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if (-not $p) { return $false }
            $fg = Get-ForegroundPid
            if ($fg -and $procId -eq $fg) { return $false }   # 前台进程保护双保险
            if (-not (Test-ShouldDemote -CurClass $p.PriorityClass -Level $level)) {
                Write-RuleLog "INFO" "规则动作: demote 跳过 $($Proc.Name)($procId)（当前 $($p.PriorityClass) 已不高于目标，不升权）"
                return $false
            }
            if ($level -eq 'idle') { $p.PriorityClass = 'Idle' } else { $p.PriorityClass = 'BelowNormal' }
            Write-RuleLog "INFO" "规则动作: demote $($Proc.Name)($procId) level=$level"
            return $true
        }
        'ecoqos' {
            return Set-EcoQos -ProcId $procId -On $true
        }
        'affinity' {
            if (-not $Then.cores) { return $false }
            return Set-ProcessAffinity -ProcId $procId -Cores $Then.cores
        }
        'trim' {
            try {
                $h = (Get-Process -Id $procId -ErrorAction Stop).Handle
                [PowerFocus.Native]::EmptyWorkingSet($h) | Out-Null
                Write-RuleLog "INFO" "规则动作: trim $($Proc.Name)($procId)"
                return $true
            } catch { return $false }
        }
        'power' {
            $plan = if ($Then.plan) { $Then.plan } else { 'high' }
            if ($plan -eq 'high') {
                & powercfg /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c 2>$null | Out-Null
            } else {
                & powercfg /setactive 381b4222-f694-41f0-9685-ff5bb260df2e 2>$null | Out-Null
            }
            Write-RuleLog "INFO" "规则动作: power plan=$plan"
            return $true
        }
        default { Write-RuleLog "WARN" "未知规则动作: $($Then.action)"; return $false }
    }
}

# ---------- EcoQoS 效率模式（官方功率节流 API） ----------
function Set-EcoQos {
    param([int]$ProcId, [bool]$On)
    # 03：入口先复查 PID。补给快照（内核 L601 Get-Process）到执行之间是 TOCTOU 窗口，
    # 短命进程可能已退出；这种情况静默跳过，不重试、不打 WARN。
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    try {
        $state = New-Object PowerFocus.RulesNative+PROCESS_POWER_THROTTLING_STATE
        $state.Version = 1
        $state.ControlMask = 1          # PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        $state.StateMask = if ($On) { 1 } else { 0 }
        $ok = [PowerFocus.RulesNative]::SetProcessInformation($p.Handle, 4, [ref]$state, [uint32][System.Runtime.InteropServices.Marshal]::SizeOf($state))
        Write-RuleLog "INFO" "规则动作: ecoqos $($p.Name)($ProcId) on=$On ok=$ok"
        return $ok
    } catch {
        Write-RuleLog "WARN" "EcoQoS 失败($ProcId): $_"
        return $false
    }
}

# ---------- CPU 亲和性绑核（SetProcessAffinityMask） ----------
function Set-ProcessAffinity {
    param([int]$ProcId, [string]$Cores)
    try {
        $p = Get-Process -Id $ProcId -ErrorAction Stop
        $mask = 0
        foreach ($part in ($Cores -split ',')) {
            $part = $part.Trim()
            if ($part -match '^(\d+)-(\d+)$') {
                for ($c = [int]$matches[1]; $c -le [int]$matches[2]; $c++) { $mask = $mask -bor ([bigint]1 -shl $c) }
            } elseif ($part -match '^\d+$') {
                $mask = $mask -bor ([bigint]1 -shl [int]$part)
            }
        }
        if ($mask -eq 0) { return $false }
        $sysMask = [System.UIntPtr]::Zero
        $ok = [PowerFocus.RulesNative]::SetProcessAffinityMask($p.Handle, [System.UIntPtr]::new([uint64]$mask), [ref]$sysMask)
        Write-RuleLog "INFO" "规则动作: affinity $($p.Name)($ProcId) cores=$Cores mask=$mask ok=$ok"
        return $ok
    } catch {
        Write-RuleLog "WARN" "affinity 失败($ProcId): $_"
        return $false
    }
}

# ---------- 还原（until 条件满足或规则失配） ----------
function Restore-RuleAction {
    param([string]$Key, [object]$Proc)
    $rec = $script:RuleActive[$Key]
    if ($null -eq $rec) { return }
    try {
        $p = Get-Process -Id $rec.ProcId -ErrorAction Stop
        if ($rec.Prev) {
            $cls = [System.Diagnostics.ProcessPriorityClass]::$($rec.Prev)
            $p.PriorityClass = $cls
            Write-RuleLog "INFO" "规则还原: $($p.Name)($($rec.ProcId)) -> $($rec.Prev)"
        }
    } catch {
        if ($rec.Prev) { Write-RuleLog "WARN" "还原失败(进程可能已退出): $Key" }
    }
    $script:RuleActive.Remove($Key) | Out-Null
}

# ---------- 单次评估（每 2 秒由 Timer 调用） ----------
function Invoke-RulesEngineOnce {
    # 双保险：tick 里已有 if ($script:RulesRunning) 门禁，但这里再兜一次，
    # 避免将来有人改 tick 或别处直接调用时，停机状态仍去改进程优先级。
    if (-not $script:RulesRunning) { return }
    $rules = Read-RuleFile
    if (-not $rules) { return }
    $fgPid = Get-ForegroundPid
    $now = Get-Date
    $procs = @(Get-Process -ErrorAction SilentlyContinue)
    $cpuMap = Update-CpuPctMap -Procs $procs
    $live = @{}
    foreach ($p in $procs) { $live[[int]$p.Id] = $true }

    # ---- 新进程追踪（on_start 规则的唯一依据） ----
    # 为什么不能靠 CPU：新进程第一次采样必然拿到 0（增量需要两次快照），
    # 所以纯 CPU 规则对新进程至少慢一个采样周期 + for_seconds。
    # 「一启动就套动作」只能靠 PID 首次出现来判定。
    $fresh = @{}
    foreach ($p in $procs) {
        $procId0 = [int]$p.Id
        if (-not $script:SeenPids.ContainsKey($procId0)) { $fresh[$procId0] = $true }
        $script:SeenPids[$procId0] = $now
    }
    # 清掉已退出的 PID，否则 PID 复用时会把它误认成老进程、on_start 永不触发
    foreach ($k in @($script:SeenPids.Keys)) {
        if (-not $live.ContainsKey([int]$k)) { $script:SeenPids.Remove($k) }
    }

    foreach ($rule in $rules) {
        if (-not $rule.enabled) { continue }
        $rname = [string]$rule.name
        if (-not $rname) { continue }

        # 候选进程：
        #   - on_start 规则 → 只看"本轮刚出现"的 PID，必须带 process_name（防对所有新进程开火）
        #   - 规则写了 process_name → 按名字正则筛（同名多进程全部纳入）
        #   - 没写 process_name（"后台高 CPU"这类通用规则）→ 按 CPU 降序取前 12 个
        # 旧实现只取 $targets[0]，通用规则永远落在 Get-Process 的第一个元素上，
        # 那是台静止进程，cpu_gt_pct 永不成立——实测该规则历史触发 0 次。
        $isOnStart = [bool]$rule.when.on_start
        if ($isOnStart) {
            if (-not $rule.when.process_name) {
                Write-RuleLog "WARN" "规则 $rname 声明 on_start 却没写 process_name，已跳过（否则会对所有新进程开火）"
                continue
            }
            $cands = @($procs | Where-Object {
                $fresh.ContainsKey([int]$_.Id) -and $_.Name -match $rule.when.process_name })
        } elseif ($rule.when.process_name) {
            $cands = @($procs | Where-Object { $_.Name -match $rule.when.process_name })
        } else {
            $cands = @($procs | Sort-Object { [double]$cpuMap[[int]$_.Id] } -Descending |
                       Select-Object -First 12)
        }
        # 注意：这里不能 continue —— 候选为空时仍要走阶段二，
        # 否则「目标进程还在但已不掉出候选」的 active 项会永远等不到还原。
        $needSec = if ($isOnStart) { 0 } elseif ($rule.when.for_seconds) { [double]$rule.when.for_seconds } else { 0 }

        # ---- 阶段一：对候选进程做「触发」判定 ----
        foreach ($p in $cands) {
            $procId = [int]$p.Id
            $key = "$rname-$procId"
            if ($script:RuleActive.ContainsKey($key)) { continue }   # 已生效的交给阶段二
            $cpu = [double]$cpuMap[$procId]
            $isFg = ($fgPid -and $procId -eq $fgPid)
            if ($isOnStart) {
                # on_start 不看 CPU/内存（新进程第一次采样必然是 0），
                # 但仍要过一遍保护性条件：系统关键进程名 + 系统目录路径一律不动。
                $condOk = Test-RuleCondition -Cond @{ not_in_whitelist = $true } -Proc $p `
                            -CpuPct $cpu -IntervalSec 2.0 -IsForeground $isFg
            } else {
                $condOk = Test-RuleCondition -Cond $rule.when -Proc $p -CpuPct $cpu -IntervalSec 2.0 -IsForeground $isFg
            }

            if (-not $condOk) { $script:RuleConditionAt.Remove($key) | Out-Null; continue }
            if (-not $script:RuleConditionAt.ContainsKey($key)) { $script:RuleConditionAt[$key] = $now }
            if (((($now - $script:RuleConditionAt[$key]).TotalSeconds) -ge $needSec)) {
                $prevCls = $null
                try { $prevCls = [string]$p.PriorityClass } catch {}
                if (Invoke-RuleAction -Then $rule.then -Proc $p) {
                    $script:RuleActive[$key] = @{ ProcId = $procId; Since = $now; Rule = $rname; Prev = $prevCls }
                    $script:RuleReleaseAt.Remove($key) | Out-Null
                    if (-not $script:RuleFireCount.ContainsKey($rname)) { $script:RuleFireCount[$rname] = 0 }
                    $script:RuleFireCount[$rname]++
                    Write-RuleLog "INFO" "规则触发: $rname -> $($p.Name)($procId) cpu=$cpu%"
                }
            }
        }

        # ---- 阶段二：对全部已生效项做「还原」判定 ----
        # 必须独立于候选集：进程负载掉到 0 后不会出现在「CPU 前 12 名」里，
        # 若还把 until 检查绑在候选上，它会永远等不到还原（实测 node 降到 0%
        # 仍卡在 BelowNormal 34 秒）。旧实现单独遍历 active 表反而是对的。
        foreach ($key in @($script:RuleActive.Keys)) {
            $rec = $script:RuleActive[$key]
            if ($rec.Rule -ne $rname) { continue }
            if (-not $rule.until) { continue }
            $procId = [int]$rec.ProcId
            $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
            if (-not $p) { continue }        # 退出清理在循环外统一做
            $cpu = [double]$cpuMap[$procId]
            $isFg = ($fgPid -and $procId -eq $fgPid)
            $ucond = Test-RuleCondition -Cond $rule.until -Proc $p -CpuPct $cpu -IntervalSec 2.0 -IsForeground $isFg
            if (-not $ucond) { $script:RuleReleaseAt.Remove($key) | Out-Null; continue }
            if (-not $script:RuleReleaseAt.ContainsKey($key)) { $script:RuleReleaseAt[$key] = $now }
            $needU = if ($rule.until.for_seconds) { [double]$rule.until.for_seconds } else { 0 }
            if (((($now - $script:RuleReleaseAt[$key]).TotalSeconds) -ge $needU)) {
                Restore-RuleAction -Key $key -Proc $p
                $script:RuleConditionAt.Remove($key) | Out-Null
                $script:RuleReleaseAt.Remove($key) | Out-Null
            }
        }
    }

    # 进程已退出的残留状态：无法还原，只能丢弃（否则 RuleActive 会一直挂着一个不存在的 PID）
    foreach ($key in @($script:RuleActive.Keys)) {
        $rid = [int]$script:RuleActive[$key].ProcId
        if (-not $live.ContainsKey($rid)) {
            $script:RuleActive.Remove($key) | Out-Null
            $script:RuleReleaseAt.Remove($key) | Out-Null
            $script:RuleConditionAt.Remove($key) | Out-Null
        }
    }

    # 状态落盘（心跳上报）
    Update-RulesState -ForegroundPid $fgPid
}

# 抽成独立函数：停引擎时 tick 已不再调用评估，需要单独落一次盘，
# 否则外部（pf rules / pf_rules_list / MCP）会长期读到 running=true 的假状态。
function Update-RulesState {
    param([int]$ForegroundPid = 0)
    $activeList = @()
    foreach ($key in $script:RuleActive.Keys) {
        $rec = $script:RuleActive[$key]
        $since = 0
        try { $since = [int]((Get-Date) - $rec.Since).TotalSeconds } catch {}
        $activeList += [pscustomobject]@{ rule = $rec.Rule; pid = $rec.ProcId; seconds = $since }
    }
    $fire = [pscustomobject]@{}
    foreach ($k in $script:RuleFireCount.Keys) { Add-Member -InputObject $fire -NotePropertyName $k -NotePropertyValue $script:RuleFireCount[$k] }
    $state = [pscustomobject]@{
        time = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
        running = $script:RulesRunning
        foreground_pid = $ForegroundPid
        rules_active = $activeList
        fire_counts = $fire
    }
    try {
        $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $script:RulesStateFile -Encoding utf8
    } catch {}
}

# ---------- 启动 / 停止 ----------
# 设计：不建独立 Timer（System.Timers.Timer 事件线程会并发重入，
#       破坏 PowerShell runspace 输出管线——实测已踩坑）。
# 评估由 v2 命令总线 tick（单线程 2s 循环）顺带调用 Invoke-RulesEngineOnce。
function Start-RulesEngine {
    if ($script:RulesRunning) { Write-RuleLog "WARN" "规则引擎已在运行"; return }
    $script:RulesRunning = $true
    try { Invoke-RulesEngineOnce } catch { Write-RuleLog "WARN" "首次评估异常: $_" }
    Write-RuleLog "INFO" "规则引擎已启动（挂接命令总线 tick，2s 评估）: $script:RuleFile"
}

function Stop-RulesEngine {
    if (-not $script:RulesRunning) { return }
    $script:RulesRunning = $false
    # 还原全部已触发状态
    foreach ($key in @($script:RuleActive.Keys)) {
        Restore-RuleAction -Key $key -Proc $null
    }
    $script:RuleConditionAt.Clear()
    $script:RuleReleaseAt.Clear()
    # 必须立刻落盘：tick 已停止调用评估，不会再写 state，
    # 否则外部（pf rules / pf_rules_list / MCP）会长期读到 running=true 的假状态。
    try { Update-RulesState } catch { Write-RuleLog "WARN" "停止后写状态失败: $_" }
    Write-RuleLog "INFO" "规则引擎已停止，全部规则状态已还原"
}
