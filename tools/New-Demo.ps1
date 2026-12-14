param([string]$Destination)

$ErrorActionPreference = 'Stop'
$sourceDir = Split-Path -Parent $PSScriptRoot
if (!$Destination) {
    $Destination = Join-Path $sourceDir '交接试用项目'
}
$destinationPath = [System.IO.Path]::GetFullPath($Destination)
$statePath = "$destinationPath-data"
if ((Test-Path -LiteralPath $destinationPath) -or (Test-Path -LiteralPath $statePath)) {
    throw '试用目录或数据目录已存在，请换一个目录。'
}
New-Item -ItemType Directory -Path $destinationPath | Out-Null
git -C $destinationPath init -q
if ($LASTEXITCODE -ne 0) { throw '创建 Git 仓库失败' }
Set-Content -LiteralPath (Join-Path $destinationPath '结果.txt') -Value '原始状态' -Encoding utf8
Set-Content -LiteralPath (Join-Path $destinationPath '.gitignore') -Value @('.hander/', '.agents/hooks.json', '.codex/hooks.json', 't3.json') -Encoding utf8
git -C $destinationPath add -- .gitignore 结果.txt
if ($LASTEXITCODE -ne 0) { throw '添加演示文件失败' }
git -C $destinationPath -c user.name='Hander Demo' -c user.email=demo@example.invalid commit -qm '演示基线'
if ($LASTEXITCODE -ne 0) { throw '建立演示基线失败' }
python (Join-Path $sourceDir 'hander.py') --project $destinationPath init --enable --install --state $statePath
if ($LASTEXITCODE -ne 0) { throw '登记演示项目失败' }
