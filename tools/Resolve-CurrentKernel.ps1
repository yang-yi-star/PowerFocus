#Requires -Version 7.0
# 当前内核统一定位器；只读，不启动内核。

function Resolve-PowerFocusKernelEntry {
    param([Parameter(Mandatory = $true)][string]$Root)

    $pointer = Join-Path $Root 'versions\current.json'
    if (-not (Test-Path -LiteralPath $pointer -PathType Leaf)) { throw "缺少内核指针：$pointer" }
    $current = Get-Content -LiteralPath $pointer -Raw -Encoding utf8 | ConvertFrom-Json
    $kernelDir = Join-Path $Root ("versions\{0}" -f $current.version)
    $manifestPath = Join-Path $kernelDir 'MANIFEST.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw "缺少内核清单：$manifestPath" }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding utf8 | ConvertFrom-Json
    $entry = Join-Path $kernelDir ([string]$manifest.entry)
    if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) { throw "当前内核入口不存在：$entry" }
    return $entry
}
