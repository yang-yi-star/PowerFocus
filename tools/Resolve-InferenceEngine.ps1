#Requires -Version 7.0
# PowerFocus 推理引擎统一定位器。仅供各工具 dot-source，不直接执行写操作。

function Get-PowerFocusInferenceConfig {
    param([Parameter(Mandatory = $true)][string]$Root)

    $merged = [ordered]@{}
    foreach ($name in @('inference.example.json', 'inference.local.json')) {
        $path = Join-Path (Join-Path $Root 'config') $name
        if (-not (Test-Path -LiteralPath $path)) { continue }
        try {
            $cfg = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json
        } catch {
            throw "推理配置不是合法 JSON：$path；$($_.Exception.Message)"
        }
        foreach ($prop in $cfg.PSObject.Properties) {
            if ($prop.Name -eq 'llama_cpp') {
                if (-not $merged.llama_cpp) { $merged.llama_cpp = @{} }
                foreach ($engineProp in $prop.Value.PSObject.Properties) {
                    $merged.llama_cpp[$engineProp.Name] = $engineProp.Value
                }
            } elseif ($prop.Name -notlike '_*') {
                $merged[$prop.Name] = $prop.Value
            }
        }
    }
    return $merged
}

function Resolve-LlamaServerExe {
    param([Parameter(Mandatory = $true)][string]$Root)

    if ($env:LLAMA_SERVER_EXE) {
        if (-not (Test-Path -LiteralPath $env:LLAMA_SERVER_EXE -PathType Leaf)) {
            throw "LLAMA_SERVER_EXE 指向的文件不存在：$env:LLAMA_SERVER_EXE"
        }
        return (Resolve-Path -LiteralPath $env:LLAMA_SERVER_EXE).Path
    }

    $cfg = Get-PowerFocusInferenceConfig -Root $Root
    $configured = [string]$cfg.llama_cpp.server_exe
    if ($configured) {
        $candidate = if ([System.IO.Path]::IsPathRooted($configured)) {
            $configured
        } else {
            Join-Path $Root $configured
        }
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }

    $command = Get-Command 'llama-server.exe' -ErrorAction SilentlyContinue
    if ($command -and (Test-Path -LiteralPath $command.Source -PathType Leaf)) {
        return $command.Source
    }

    $bundled = Join-Path $Root '.venv\llama.cpp\bin\llama-server.exe'
    if (Test-Path -LiteralPath $bundled -PathType Leaf) { return $bundled }

    throw "未找到 llama-server.exe。请设置 LLAMA_SERVER_EXE，或复制 config\inference.example.json 为 config\inference.local.json 并填写 llama_cpp.server_exe。"
}

function Resolve-PowerFocusModelPath {
    param([Parameter(Mandatory = $true)][string]$Root)

    if ($env:POWERFOCUS_MODEL_PATH) { return $env:POWERFOCUS_MODEL_PATH }
    $cfg = Get-PowerFocusInferenceConfig -Root $Root
    $configured = [string]$cfg.default_model_path
    if (-not $configured) { return '' }
    if ([System.IO.Path]::IsPathRooted($configured)) { return $configured }
    return [System.IO.Path]::GetFullPath((Join-Path $Root $configured))
}
