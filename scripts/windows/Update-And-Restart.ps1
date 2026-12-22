# Pull latest main, rebuild frontend when needed, keep Django running.
# Intended for Windows Task Scheduler every few minutes.

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "_common.ps1")

Set-Location $script:RepoRoot
Ensure-LogDir
Write-UpdateLog "==== auto-update start ===="

if (-not (Test-Path (Join-Path $script:RepoRoot ".git"))) {
    throw "Not a git repo: $script:RepoRoot"
}

$before = (git rev-parse HEAD).Trim()
Write-UpdateLog "Current HEAD=$before"

git fetch $script:Remote $script:Branch
if ($LASTEXITCODE -ne 0) { throw "git fetch failed" }

# 勿用 `git pull --ff-only origin main`：新版 Git 在「已 fetch 同 ref」后再 pull
# 会报 fatal: Cannot fast-forward to multiple branches。
# 部署机只需要把当前分支快进到 origin/<branch>。
$tracking = "$($script:Remote)/$($script:Branch)"
$curBranch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($curBranch -ne $script:Branch) {
    Write-UpdateLog "Checkout $($script:Branch) (was $curBranch)"
    git checkout $script:Branch
    if ($LASTEXITCODE -ne 0) { throw "git checkout $($script:Branch) failed" }
}
git merge --ff-only $tracking
if ($LASTEXITCODE -ne 0) { throw "git merge --ff-only $tracking failed" }

$after = (git rev-parse HEAD).Trim()

# 和「正在运行的服务」比，而不是只和本轮拉取前比：手动 git pull 后也要重启。
$running = Get-RunningCommit
$serviceUp = (Get-ListenPids -Port $script:Port).Count -gt 0
$runningUnknown = $serviceUp -and -not $running
$base = if ($running) { $running } else { $before }
$changed = ($base -ne $after) -or $runningUnknown
Write-UpdateLog "After pull HEAD=$after running=$(if ($running) { $running } else { 'unknown' }) changed=$changed"

$needFrontendBuild = $false
$needPipInstall = $false
$needMigrate = $false

if ($runningUnknown) {
    # 服务由旧版脚本启动、没有记录提交：无法算差异，按全量更新处理一次。
    $needFrontendBuild = $true
    $needMigrate = $true
} elseif ($changed) {
    $diffFiles = git diff --name-only "$base" "$after"
    if ($diffFiles | Select-String -Pattern '^(frontend/|package-lock\.json)') {
        $needFrontendBuild = $true
    }
    if ($diffFiles | Select-String -Pattern '^(requirements\.txt|backend/requirements\.txt|environment\.yml)') {
        $needPipInstall = $true
    }
    if ($diffFiles | Select-String -Pattern '^backend/.*/migrations/') {
        $needMigrate = $true
    }
    # First-time or missing dist after pull of frontend changes
    if (-not (Test-Path (Join-Path $script:RepoRoot "frontend\dist\index.html"))) {
        $needFrontendBuild = $true
    }
} elseif (-not (Test-Path (Join-Path $script:RepoRoot "frontend\dist\index.html"))) {
    $needFrontendBuild = $true
}

if ($needPipInstall) {
    Write-UpdateLog "Installing Python requirements..."
    & $script:PythonExe -m pip install -r (Join-Path $script:RepoRoot "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

# 无代码变更且服务已在听端口：不要启动 Django。
# 每 5 分钟无条件 migrate 会冷启动 Django，退出时再清理 MCP，形成定时空转。
if (-not $changed -and $serviceUp -and -not $needFrontendBuild -and -not $needPipInstall) {
    Sync-BundledSkills
    Start-ReviewWorker
    Start-CeleryBeat
    Write-UpdateLog "Idle tick: skip Django migrate (worker/beat already resident or just ensured)"
    Write-UpdateLog "==== auto-update done ===="
    exit 0
}

# 有代码或运行提交变化时，先回归。失败则保留当前健康服务，不切换。
if ($changed) {
    try {
        Invoke-ReleaseRegression
    } catch {
        Write-UpdateLog "Release regression failed; keeping current services: $($_.Exception.Message)"
        Write-UpdateLog "==== auto-update aborted ===="
        throw
    }
}

# 只有迁移文件变化，或运行中的提交未知时才 migrate。
# migrate / 前端构建都在旧进程仍监听时完成。
if ($needMigrate -or $runningUnknown) {
    Write-UpdateLog "Running Django migrations..."
    Push-Location (Join-Path $script:RepoRoot "backend")
    try {
        & $script:PythonExe manage.py migrate --noinput
        if ($LASTEXITCODE -ne 0) { throw "migrate failed" }
    } finally {
        Pop-Location
    }
} else {
    Write-UpdateLog "Skip Django migrate (no migration diff)."
}

if ($needFrontendBuild) {
    try {
        Invoke-FrontendBuild
    } catch {
        Write-UpdateLog "Frontend build failed; keeping current services: $($_.Exception.Message)"
        throw
    }
}

Sync-BundledSkills

if ($changed) {
    Write-UpdateLog "Code changed and new version artifacts are ready; restarting Django, worker and beat..."
    $chatIdle = Wait-ChatIdleBeforeRestart -IdleSec 12 -MaxWaitSec 90
    if (-not $chatIdle) {
        Write-UpdateLog "Active chat detected; keeping current services alive and deferring restart"
        Write-UpdateLog "==== auto-update deferred ===="
        exit 0
    }
    Stop-CeleryBeat
    Stop-ReviewWorker
    Stop-KnowledgeCenter
    Start-KnowledgeCenter
    Start-ReviewWorker
    Start-CeleryBeat
    $ready = Wait-ServiceReady -ExpectedCommit $after -TimeoutSec 60
    if (-not $ready) {
        throw "New version did not become healthy; check django logs"
    }
    Write-ReleaseRecord -Payload $ready
} else {
    $listening = Get-ListenPids -Port $script:Port
    if ($listening.Count -eq 0) {
        Write-UpdateLog "No update, but service down — starting Django..."
        Start-KnowledgeCenter
        $ready = Wait-ServiceReady -ExpectedCommit $after -TimeoutSec 60
        if ($ready) { Write-ReleaseRecord -Payload $ready }
    } else {
        Write-UpdateLog "No update, service already running"
    }
    # worker / beat 可能自己挂掉，单独补起
    Start-ReviewWorker
    Start-CeleryBeat
}

Write-UpdateLog "==== auto-update done ===="
