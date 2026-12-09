<#
.SYNOPSIS
    一键在本机打包 SteamNest 后端 + SteamNestFrontEnd 前端构建产物（不含任何本机密钥），
    生成单个 steamnest-release.tar.gz 供 scp 上传至京东云服务器部署。
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1
    powershell -ExecutionPolicy Bypass -File E:\projects2\SteamNest\deploy\pack-release.ps1 -SkipFrontendBuild
#>
[CmdletBinding()]
param(
    [string]$BackendRepo = '',
    [string]$FrontendRepo = '',
    [string]$OutputArchive = '',
    [switch]$SkipFrontendBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $BackendRepo) { $BackendRepo = (Resolve-Path (Join-Path $scriptDir '..')).Path }
if (-not $FrontendRepo) { $FrontendRepo = (Resolve-Path (Join-Path $BackendRepo '..\SteamNestFrontEnd')).Path }
if (-not $OutputArchive) { $OutputArchive = Join-Path $BackendRepo 'steamnest-release.tar.gz' }

if (-not (Test-Path (Join-Path $BackendRepo 'backend\Dockerfile'))) {
    throw "未找到后端仓库目录: $BackendRepo"
}
if (-not (Test-Path (Join-Path $FrontendRepo 'package.json'))) {
    throw "未找到前端仓库目录: $FrontendRepo"
}

if (-not $SkipFrontendBuild) {
    Write-Host '=== [1/4] 本地构建用户端前端 (npm run build) ===' -ForegroundColor Cyan
    Push-Location $FrontendRepo
    try {
        npm run build
        if ($LASTEXITCODE -ne 0) {
            throw "前端构建失败 (exit=$LASTEXITCODE)"
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Host '=== [1/4] 跳过前端构建，直接复用现有 dist/ ===' -ForegroundColor Yellow
}

$distDir = Join-Path $FrontendRepo 'dist'
if (-not (Test-Path (Join-Path $distDir 'index.html'))) {
    throw "前端构建产物不存在: $distDir\index.html"
}

Write-Host '=== [2/4] 整理干净的发布暂存目录（严格排除密钥与本地数据） ===' -ForegroundColor Cyan
$stageDir = Join-Path ([System.IO.Path]::GetTempPath()) ("steamnest-stage-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path "$stageDir\repo\backend" -Force | Out-Null
New-Item -ItemType Directory -Path "$stageDir\repo\frontend" -Force | Out-Null
New-Item -ItemType Directory -Path "$stageDir\repo\deploy" -Force | Out-Null
New-Item -ItemType Directory -Path "$stageDir\web" -Force | Out-Null

try {
    # 后端源码：复制 Dockerfile、requirements、Alembic 配置/迁移、app/、config_sample/
    Copy-Item (Join-Path $BackendRepo 'backend\Dockerfile') "$stageDir\repo\backend\"
    Copy-Item (Join-Path $BackendRepo 'backend\requirements.txt') "$stageDir\repo\backend\"
    Copy-Item (Join-Path $BackendRepo 'backend\alembic.ini') "$stageDir\repo\backend\"
    Copy-Item (Join-Path $BackendRepo 'backend\migrations') "$stageDir\repo\backend\migrations" -Recurse
    Copy-Item (Join-Path $BackendRepo 'backend\app') "$stageDir\repo\backend\app" -Recurse
    if (Test-Path (Join-Path $BackendRepo 'backend\config_sample')) {
        Copy-Item (Join-Path $BackendRepo 'backend\config_sample') "$stageDir\repo\backend\config_sample" -Recurse
    }
    # 清理 __pycache__ / *.pyc
    Get-ChildItem -Path "$stageDir\repo\backend" -Recurse -Force |
        Where-Object { ($_.PSIsContainer -and $_.Name -eq '__pycache__') -or (-not $_.PSIsContainer -and $_.Extension -eq '.pyc') } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    # 管理后台与部署配置
    Copy-Item (Join-Path $BackendRepo 'frontend\*') "$stageDir\repo\frontend\" -Recurse
    Copy-Item (Join-Path $BackendRepo 'deploy\*') "$stageDir\repo\deploy\" -Recurse

    # 统一把 deploy/*.sh 规范为 LF 换行，避免在 Linux 上报 \r 错误
    Get-ChildItem -Path "$stageDir\repo\deploy" -Filter '*.sh' -File | ForEach-Object {
        $text = [System.IO.File]::ReadAllText($_.FullName)
        $lf = $text.Replace("`r`n", "`n")
        [System.IO.File]::WriteAllText($_.FullName, $lf, (New-Object System.Text.UTF8Encoding($false)))
    }

    # 用户端前端构建产物
    Copy-Item (Join-Path $distDir '*') "$stageDir\web\" -Recurse

    # 若本地已有同步好的社区荣誉图标，一并打包（避免服务器拉 Steam CDN）
    $awardsMediaDir = Join-Path $FrontendRepo '.awards-media'
    if (Test-Path (Join-Path $awardsMediaDir 'current.json')) {
        New-Item -ItemType Directory -Path "$stageDir\awards-media" -Force | Out-Null
        Copy-Item (Join-Path $awardsMediaDir '*') "$stageDir\awards-media\" -Recurse
        Write-Host '[ok] 已附带本地 .awards-media 荣誉图标资源' -ForegroundColor Green
    }

    Write-Host '=== [3/4] 生成单文件发布包 ===' -ForegroundColor Cyan
    if (Test-Path $OutputArchive) {
        Remove-Item $OutputArchive -Force
    }
    # Git for Windows 的 GNU tar 会把 'E:\...' 误判为远程主机（Cannot connect to E:），
    # 优先使用 Windows 自带的 bsdtar，保证绝对路径可用。
    $tarExe = Join-Path $env:SystemRoot 'System32\tar.exe'
    if (-not (Test-Path $tarExe)) { $tarExe = 'tar' }
    & $tarExe -czf $OutputArchive -C $stageDir .
    if ($LASTEXITCODE -ne 0) {
        throw "tar 打包失败 (exit=$LASTEXITCODE)"
    }

    $sizeMB = [Math]::Round((Get-Item $OutputArchive).Length / 1MB, 2)
    Write-Host "=== [4/4] 打包完成: $OutputArchive (${sizeMB} MB) ===" -ForegroundColor Green
    Write-Host ''
    Write-Host '下一步（标准 scp + ssh 部署，遵循 docs/jdcloud-release-runbook.md）：' -ForegroundColor Yellow
    Write-Host '  1. 上传发布包到服务器 /tmp/：'
    Write-Host "     scp `"$OutputArchive`" root@<服务器IP>:/tmp/steamnest-release.tar.gz" -ForegroundColor White
    Write-Host '  2. SSH 登录服务器解压并执行部署脚本：'
    Write-Host '     ssh root@<服务器IP> "rm -rf /srv/steamnest/release && mkdir -p /srv/steamnest/release && tar -xzf /tmp/steamnest-release.tar.gz -C /srv/steamnest/release && bash /srv/steamnest/release/repo/deploy/jdcloud-deploy.sh"' -ForegroundColor White
} finally {
    if (Test-Path $stageDir) {
        Remove-Item $stageDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
