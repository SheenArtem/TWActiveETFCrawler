#Requires -Version 7.0
<#
.SYNOPSIS
本機排程：從這台電腦補兆豐 00996A 的持股，重生受影響的報表，推上 main；順便維護本機的持股封存檔。

.DESCRIPTION
GitHub runner 被兆豐前端的 Akamai 依來源 IP 擋，每日班次抓不到 00996A；台灣的一般網路正常。
這支在「專用的 clone」裡跑，不碰開發用的工作目錄：

  等每日班次結束 -> 同步到 origin/main -> 封存（python scripts/archive_holdings.py prune）
  -> python scripts/backfill_megafunds.py -> 有變更就 commit -> push

封存是附帶的工作：本機封存檔（$ArchiveDir\etf_holdings_archive.db）同步成 repo 資料庫的超集合；repo 資料庫超過保留範圍時，
較早的列先確認封存檔裡有一模一樣的一列才刪（大多數日子不需要清，資料庫不變）。封存失敗不擋回補的 commit 與 push，
只讓最後的結束碼變成 1。規則見 .ai/guides/data-archive.md。

專用 clone 與排程由 scripts/setup_local_megafunds_job.ps1 建立。紀錄寫在專用 clone 旁邊的 logs 目錄。
做法與維護方式見 .ai/guides/data-sources.md「兆豐：GitHub runner 被 Akamai 依來源 IP 擋」。

防呆：
- 只在帶有標記檔 .megafill-clone、且 origin 是 TWActiveETFCrawler 的目錄裡動作。這支會 git reset --hard，
  絕不可以對著開發用的目錄跑。
- 每日班次（Daily ETF Scraper）正在跑時先等它結束：兩邊都會改 binary 的 DB，後 push 的那一邊會失敗。
- push 被拒（中間有人先推了）就重新同步、整個重做，最多三次。
- 同一時間只跑一份；憑證過期時直接失敗，不跳出登入視窗卡住。

結束碼：0 = 補完並推上去，或沒有要補的；1 = 失敗（原因在紀錄檔最後幾行）。封存失敗過也是 1（回補照常 commit、push）。

.PARAMETER RepoDir
專用 clone 的位置。

.PARAMETER NoPush
只做到 commit，不 push（測試用）。

.PARAMETER ArchiveDir
本機封存檔 etf_holdings_archive.db 所在的目錄（不存在時第一次封存會建立）。

.PARAMETER KeepDays
repo 資料庫保留最近幾個日曆天；0 = 用 scripts/archive_holdings.py 的預設（KEEP_DAYS）。

.PARAMETER NoArchive
整段跳過封存：不同步封存檔，也不清 repo 資料庫。
#>
param(
    [string]$RepoDir = (Join-Path $env:LOCALAPPDATA 'TWActiveETFCrawler\megafill\repo'),
    [switch]$NoPush,
    [string]$ArchiveDir = (Join-Path $env:LOCALAPPDATA 'TWActiveETFCrawler\archive'),
    [int]$KeepDays = 0,
    [switch]$NoArchive
)

$ErrorActionPreference = 'Stop'
# python 與 git 的輸出一律當 UTF-8 讀（主控台預設是 Big5，中文會變亂碼）
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch { }
$env:PYTHONUTF8 = '1'
# 憑證過期時不要跳出登入視窗：排程是隱藏視窗，會一直卡到逾時
$env:GIT_TERMINAL_PROMPT = '0'
$env:GCM_INTERACTIVE = 'never'

$logDir = Join-Path (Split-Path $RepoDir -Parent) 'logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$logFile = Join-Path $logDir ("megafill-{0}.log" -f (Get-Date -Format 'yyyy-MM'))

function Write-Log {
    param([string]$Message)
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    Add-Content -Path $logFile -Value $line -Encoding utf8
}

function Invoke-Git {
    # 在專用 clone 裡跑 git；失敗就丟例外並帶上輸出
    $gitOutput = & git -C $RepoDir @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') 失敗：$($gitOutput -join ' | ')" }
    return $gitOutput
}

function Wait-DailyScraper {
    # 每日班次正在跑（或排隊中）就等，最多等 20 分鐘。查不到（gh 沒登入、沒網路）就照常繼續，只記一筆。
    for ($i = 0; $i -lt 40; $i++) {
        $runsJson = & gh run list --repo SheenArtem/TWActiveETFCrawler --workflow daily-scraper.yml --limit 5 --json status 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $runsJson) { Write-Log '查不到每日班次的狀態（gh 無法使用），照常繼續'; return }
        $busy = @(($runsJson | ConvertFrom-Json) | Where-Object { $_.status -ne 'completed' }).Count
        if ($busy -eq 0) { return }
        if ($i -eq 0) { Write-Log '每日班次正在跑，等它結束' }
        Start-Sleep -Seconds 30
    }
    Write-Log '等了 20 分鐘每日班次還沒結束，照常繼續'
}

$mutex = [System.Threading.Mutex]::new($false, 'Local\TWActiveETFCrawler-MegaBackfill')
$exitCode = 1
$haveLock = $false
$archiveFailure = $null   # 封存失敗過就記下原因：不擋回補，但最後的結束碼是 1
try {
    try { $haveLock = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $haveLock = $true }
    if (-not $haveLock) {
        Write-Log '另一份回補正在跑，這一次不執行'
        exit 0
    }
    Write-Log "=== 開始（RepoDir=$RepoDir）"
    if (-not (Test-Path (Join-Path $RepoDir '.megafill-clone'))) {
        throw "找不到標記檔 $RepoDir\.megafill-clone：這不是專用 clone，不執行（先跑 scripts/setup_local_megafunds_job.ps1）"
    }
    $origin = (Invoke-Git remote get-url origin | Select-Object -First 1)
    if ("$origin" -notmatch 'SheenArtem[/\\]TWActiveETFCrawler(\.git)?$') { throw "origin 不是本專案：$origin" }
    $python = if ($env:MEGAFILL_PYTHON) { $env:MEGAFILL_PYTHON } else { (Get-Command python -ErrorAction Stop).Source }
    $resultFile = Join-Path $logDir 'last-result.json'
    $pythonLog = Join-Path $logDir 'last-backfill.log'
    $messageFile = Join-Path $logDir 'last-commit-message.txt'
    $archiveDb = Join-Path $ArchiveDir 'etf_holdings_archive.db'
    $archiveResultFile = Join-Path $logDir 'last-archive.json'

    $done = $false
    for ($attempt = 1; $attempt -le 3 -and -not $done; $attempt++) {
        Wait-DailyScraper
        Invoke-Git fetch --depth 1 origin main | Out-Null
        Invoke-Git reset --hard FETCH_HEAD | Out-Null
        Write-Log ("第 {0} 次：已同步到 {1}" -f $attempt, (Invoke-Git rev-parse --short HEAD | Select-Object -First 1))

        # 封存：附帶的工作，失敗只記下來、照常回補（清理在副本上做完並驗證過才換上去，失敗時資料庫不變）。
        # 放在回補之前：封存檔只收已經在 origin/main 上的內容。這一次回補的列還沒 push，push 被拒重做時它們的 id
        # 會變，先封存就會在 archive_removed 留下雜訊；它們下一次排程（當天 22:10）就會進封存檔。
        # prune 自己會先同步封存檔；大多數日子「不需要清」，資料庫不變。
        $archive = $null
        if ($NoArchive) {
            Write-Log '-NoArchive：跳過封存'
        } elseif (-not (Test-Path (Join-Path $RepoDir 'scripts\archive_holdings.py'))) {
            Write-Log '專用 clone 裡還沒有 scripts/archive_holdings.py（origin/main 還沒合併封存功能），跳過封存'
        } else {
            Remove-Item $archiveResultFile -ErrorAction SilentlyContinue
            $archiveArgs = @('scripts/archive_holdings.py', 'prune', '--source', 'data/etf_holdings.db',
                '--archive', $archiveDb, '--result-file', $archiveResultFile)
            if ($KeepDays -gt 0) { $archiveArgs += @('--keep-days', "$KeepDays") }
            try {
                Push-Location $RepoDir
                try {
                    $archiveOutput = & $python -X utf8 @archiveArgs 2>&1
                    $archiveExit = $LASTEXITCODE
                } finally { Pop-Location }
                $archiveOutput | ForEach-Object { Write-Log "  $_" }
                # 失敗時也有結果檔（pruned 是 false：資料庫沒有動）
                if (Test-Path $archiveResultFile) { $archive = Get-Content $archiveResultFile -Raw -Encoding utf8 | ConvertFrom-Json }
                if ($archiveExit -ne 0) {
                    throw "結束碼 ${archiveExit}：$(if ($archive) { $archive.message } else { '沒有結果檔，見上面的輸出' })"
                }
            } catch {
                $archiveFailure = $_.Exception.Message
                Write-Log "!! 封存失敗：$archiveFailure"
            }
        }
        $archivePruned = [bool]($archive -and $archive.pruned)

        Remove-Item $resultFile, $pythonLog -ErrorAction SilentlyContinue
        Push-Location $RepoDir
        try {
            $consoleOutput = & $python -X utf8 scripts/backfill_megafunds.py --result-file $resultFile --log-file $pythonLog 2>&1
            $backfillExit = $LASTEXITCODE
        } finally { Pop-Location }
        if (Test-Path $pythonLog) {
            Get-Content $pythonLog -Encoding utf8 | ForEach-Object { Write-Log "  $_" }
        } else {
            # 連紀錄檔都沒寫出來＝python 一開始就失敗（少套件、語法錯）；把主控台輸出留下來
            $consoleOutput | ForEach-Object { Write-Log "  $_" }
        }

        Invoke-Git add data/etf_holdings.db docs reports | Out-Null
        & git -C $RepoDir diff --cached --quiet
        if ($LASTEXITCODE -eq 0) {
            if ($backfillExit -eq 0) { Write-Log '=== 完成：沒有要補的資料'; $exitCode = 0; $done = $true; break }
            throw "回補失敗（結束碼 $backfillExit），沒有任何變更"
        }

        # 回補只要正常結束就會寫結果檔（沒有要補的也寫）。沒有結果檔＝python 中途當掉，不知道它寫了什麼：
        # 不提交，封存的清理也等下一次排程重做
        if (-not (Test-Path $resultFile)) { throw "回補沒有寫出結果檔 $resultFile（結束碼 $backfillExit），這一次不提交" }
        $result = Get-Content $resultFile -Raw -Encoding utf8 | ConvertFrom-Json
        $days = @($result.inserted | Where-Object { $_ })  # 只有封存的清理改了資料庫時是空的
        if ($archivePruned) {
            $prunedRows = '{0:N0} 列持股、{1:N0} 列基金規模' -f $archive.pruned_rows.holdings, $archive.pruned_rows.fund_assets
        }
        if ($days.Count -eq 0 -and $archivePruned) {
            $body = @(
                "data: 持股資料庫清到 $($archive.pruned_before)（較早的已存本機封存檔）",
                '',
                '由 scripts/local_megafunds_job.ps1 在開發機的排程執行（scripts/archive_holdings.py prune）：',
                'repo 的資料庫只保留最近一段，較早的列先確認本機封存檔裡有一模一樣的一列才刪。',
                ('刪除 {0}；檔案 {1:N1} MiB -> {2:N1} MiB。' -f $prunedRows, ($archive.source_bytes_before / 1MB), ($archive.source_bytes_after / 1MB))
            )
            if ($backfillExit -ne 0) { $body += "注意：回補腳本回報失敗（$($result.message)），見開發機的紀錄。" }
        } else {
            $range = if ($days.Count -gt 1) { "$($days[0]) ~ $($days[-1])（$($days.Count) 天）" } else { "$($days[0])" }
            $body = @(
                "data: 本機回補兆豐 00996A $range",
                '',
                '由 scripts/local_megafunds_job.ps1 在開發機的排程執行（GitHub runner 被兆豐前端依來源 IP 擋）。',
                '只有 00996A 用新資料重生報表，其他 ETF 固定在發布當時的資料日期。'
            )
            if ($archivePruned) { $body += "repo 資料庫已清到 $($archive.pruned_before)：刪除 $prunedRows，較早的已存在本機封存檔。" }
            if (@($result.missing).Count -gt 0) { $body += "來源查不到、沒有補的日子：$(@($result.missing) -join '、')" }
            if ($backfillExit -ne 0) { $body += "注意：回補腳本回報失敗（$($result.message)），見開發機的紀錄。" }
        }
        Set-Content -Path $messageFile -Value $body -Encoding utf8
        Invoke-Git commit -q -F $messageFile | Out-Null
        Write-Log ("已 commit {0}：{1}" -f (Invoke-Git rev-parse --short HEAD | Select-Object -First 1), $body[0])

        if ($NoPush) { Write-Log '=== 完成：-NoPush，沒有 push'; $exitCode = 0; $done = $true; break }
        Wait-DailyScraper
        $pushOutput = & git -C $RepoDir push origin HEAD:main 2>&1
        $pushExit = $LASTEXITCODE
        $pushOutput | ForEach-Object { Write-Log "  $_" }
        if ($pushExit -eq 0) {
            $done = $true
            if ($backfillExit -ne 0) { throw "資料已推上去，但回補腳本回報失敗：$($result.message)" }
            Write-Log '=== 完成：已 push 到 main'
            $exitCode = 0
        } else {
            Write-Log 'push 沒成功（遠端有新的 commit，或連不上），重新同步後重做'
        }
    }
    if (-not $done) { throw '重試三次仍然 push 不上去' }
} catch {
    Write-Log "!! 失敗：$($_.Exception.Message)"
    $exitCode = 1
} finally {
    if ($haveLock) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
if ($archiveFailure) {
    # 回補與推送照原本的規則做完了；封存失敗要讓排程的結果看得出來
    Write-Log "!! 封存失敗過，結束碼 1：$archiveFailure"
    $exitCode = 1
}
exit $exitCode
