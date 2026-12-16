#Requires -Version 7.0
<#
.SYNOPSIS
本機排程：從這台電腦補 GitHub runner 抓不到的來源（兆豐 00996A、國泰 00400A）的持股，重生受影響的報表，推上 main；順便維護本機的持股封存檔，晚上那一次再觸發每日班次的後備班次。

.DESCRIPTION
GitHub runner 被兆豐與國泰前端的 Akamai 依來源網路擋，每日班次抓不到 00996A 與 00400A；台灣的一般網路正常。
這支在「專用的 clone」裡跑，不碰開發用的工作目錄：

  等每日班次結束 -> 同步到 origin/main -> 封存（python scripts/archive_holdings.py prune）
  -> python scripts/backfill_megafunds.py -> python scripts/backfill_cathay.py -> 有變更就 commit -> push
  -> 台北 21:00 以後的那一次：觸發後備班次

兩支回補腳本各補各的：其中一支回報失敗時，另一支補到的照樣 commit、push，最後的結束碼是 1。

封存是附帶的工作：本機封存檔（$ArchiveDir\etf_holdings_archive.db）同步成 repo 資料庫的超集合；repo 資料庫超過保留範圍時，
較早的列先確認封存檔裡有一模一樣的一列才刪（大多數日子不需要清，資料庫不變）。封存失敗不擋回補的 commit 與 push，
只讓最後的結束碼變成 1。規則見 .ai/guides/data-archive.md。

觸發後備班次也是附帶的工作。每日班次（Daily ETF Scraper）有來源沒抓到時，要靠當晚的後備班次再試一次；
GitHub 的 schedule 常常晚十幾個小時才產生事件，當晚等於沒有後備。所以由這支在自己的回補做完之後，用 gh 對
daily-scraper.yml 送一次 workflow_dispatch（mode=backup）：
- 只在 UTC 13:00 以後（台北 21:00 以後）觸發，也就是每天 22:10 那一次；19:10 那一次不觸發。
- 一個 UTC 日最多觸發一次：觸發成功的日期記在紀錄目錄的 last-backup-dispatch.txt。
- 這一次有沒有補到資料、回補有沒有失敗都觸發；要不要重抓由工作流程的守衛決定（見 .ai/guides/date-alignment.md）。
- -NoPush 與 -NoDispatch 不觸發；防呆檢查沒過、或另一份回補正在跑而提早結束時也不觸發。
- 觸發失敗只記下來、讓最後的結束碼變成 1；日期不記，同一個 UTC 日再跑一次（手動，或排了更晚的時間）還會再試。

專用 clone 與排程由 scripts/setup_local_megafunds_job.ps1 建立。紀錄寫在專用 clone 旁邊的 logs 目錄。
做法與維護方式見 .ai/guides/data-sources.md「兆豐：GitHub runner 被 Akamai 依來源 IP 擋」與「國泰：API 被 Akamai 擋」。

防呆：
- 只在帶有標記檔 .megafill-clone、且 origin 是 TWActiveETFCrawler 的目錄裡動作。這支會 git reset --hard，
  絕不可以對著開發用的目錄跑。
- 每日班次（Daily ETF Scraper）正在跑時先等它結束：兩邊都會改 binary 的 DB，後 push 的那一邊會失敗。
- push 被拒（中間有人先推了）就重新同步、整個重做，最多三次。
- 同一時間只跑一份；憑證過期時直接失敗，不跳出登入視窗卡住。

結束碼：0 = 補完並推上去，或沒有要補的；1 = 失敗（原因在紀錄檔最後幾行）。封存失敗過、觸發後備班次失敗也是 1（回補照常 commit、push）。

.PARAMETER RepoDir
專用 clone 的位置。

.PARAMETER NoPush
只做到 commit，不 push，也不觸發後備班次（測試用）。

.PARAMETER ArchiveDir
本機封存檔 etf_holdings_archive.db 所在的目錄（不存在時第一次封存會建立）。

.PARAMETER KeepDays
repo 資料庫保留最近幾個日曆天；0 = 用 scripts/archive_holdings.py 的預設（KEEP_DAYS）。

.PARAMETER NoArchive
整段跳過封存：不同步封存檔，也不清 repo 資料庫。

.PARAMETER NoDispatch
不觸發後備班次。
#>
param(
    [string]$RepoDir = (Join-Path $env:LOCALAPPDATA 'TWActiveETFCrawler\megafill\repo'),
    [switch]$NoPush,
    [string]$ArchiveDir = (Join-Path $env:LOCALAPPDATA 'TWActiveETFCrawler\archive'),
    [int]$KeepDays = 0,
    [switch]$NoArchive,
    [switch]$NoDispatch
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
$canDispatch = $false     # 下面兩項防呆檢查（專用 clone、origin）都過了才是 $true：沒過的環境不可以觸發後備班次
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
    $canDispatch = $true
    $python = if ($env:MEGAFILL_PYTHON) { $env:MEGAFILL_PYTHON } else { (Get-Command python -ErrorAction Stop).Source }
    # 這台電腦代補的來源，照順序跑。回補腳本的介面都一樣：--result-file、--log-file；
    # 結果檔有 inserted（補了哪幾天）、missing（沒有開盤、跳過的日子）與 message
    $sources = @(
        @{ Label = '兆豐 00996A'; Etf = '00996A'; Script = 'scripts/backfill_megafunds.py'
           ResultFile = (Join-Path $logDir 'last-result.json'); LogFile = (Join-Path $logDir 'last-backfill.log') }
        @{ Label = '國泰 00400A'; Etf = '00400A'; Script = 'scripts/backfill_cathay.py'
           ResultFile = (Join-Path $logDir 'last-result-cathay.json'); LogFile = (Join-Path $logDir 'last-backfill-cathay.log') }
    )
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

        $runs = [System.Collections.Generic.List[object]]::new()
        foreach ($source in $sources) {
            Write-Log "回補 $($source.Label)"
            Remove-Item $source.ResultFile, $source.LogFile -ErrorAction SilentlyContinue
            Push-Location $RepoDir
            try {
                $consoleOutput = & $python -X utf8 $source.Script --result-file $source.ResultFile --log-file $source.LogFile 2>&1
                $sourceExit = $LASTEXITCODE
            } finally { Pop-Location }
            if (Test-Path $source.LogFile) {
                Get-Content $source.LogFile -Encoding utf8 | ForEach-Object { Write-Log "  $_" }
            } else {
                # 連紀錄檔都沒寫出來＝python 一開始就失敗（少套件、語法錯）；把主控台輸出留下來
                $consoleOutput | ForEach-Object { Write-Log "  $_" }
            }
            $runs.Add([pscustomobject]@{ Label = $source.Label; Etf = $source.Etf; ExitCode = $sourceExit
                                         ResultFile = $source.ResultFile; Result = $null })
        }
        $failedRuns = @($runs | Where-Object { $_.ExitCode -ne 0 })

        Invoke-Git add data/etf_holdings.db docs reports | Out-Null
        & git -C $RepoDir diff --cached --quiet
        if ($LASTEXITCODE -eq 0) {
            if ($failedRuns.Count -eq 0) { Write-Log '=== 完成：沒有要補的資料'; $exitCode = 0; $done = $true; break }
            $failedCodes = foreach ($run in $failedRuns) { "$($run.Label) 結束碼 $($run.ExitCode)" }
            throw "回補失敗（$($failedCodes -join '、')），沒有任何變更"
        }

        # 回補只要正常結束就會寫結果檔（沒有要補的也寫）。沒有結果檔＝python 中途當掉，不知道它寫了什麼：
        # 不提交，封存的清理也等下一次排程重做
        foreach ($run in $runs) {
            if (-not (Test-Path $run.ResultFile)) {
                throw "$($run.Label) 的回補沒有寫出結果檔 $($run.ResultFile)（結束碼 $($run.ExitCode)），這一次不提交"
            }
            $run.Result = Get-Content $run.ResultFile -Raw -Encoding utf8 | ConvertFrom-Json
        }
        $ranges = @()        # 每個有補到資料的來源一段：「兆豐 00996A 2026-12-16」
        $filledEtfs = @()
        foreach ($run in $runs) {
            $days = @($run.Result.inserted | Where-Object { $_ })  # 這個來源沒有補到資料時是空的
            if ($days.Count -eq 0) { continue }
            $range = if ($days.Count -gt 1) { "$($days[0]) ~ $($days[-1])（$($days.Count) 天）" } else { "$($days[0])" }
            $ranges += "$($run.Label) $range"
            $filledEtfs += $run.Etf
        }
        if ($archivePruned) {
            $prunedRows = '{0:N0} 列持股、{1:N0} 列基金規模' -f $archive.pruned_rows.holdings, $archive.pruned_rows.fund_assets
        }
        if ($ranges.Count -eq 0 -and $archivePruned) {
            # 只有封存的清理改了資料庫
            $body = @(
                "data: 持股資料庫清到 $($archive.pruned_before)（較早的已存本機封存檔）",
                '',
                '由 scripts/local_megafunds_job.ps1 在開發機的排程執行（scripts/archive_holdings.py prune）：',
                'repo 的資料庫只保留最近一段，較早的列先確認本機封存檔裡有一模一樣的一列才刪。',
                ('刪除 {0}；檔案 {1:N1} MiB -> {2:N1} MiB。' -f $prunedRows, ($archive.source_bytes_before / 1MB), ($archive.source_bytes_after / 1MB))
            )
        } else {
            $body = @(
                "data: 本機回補$($ranges -join '、')",
                '',
                '由 scripts/local_megafunds_job.ps1 在開發機的排程執行（GitHub runner 被這幾家的官網前端擋）。',
                "只有 $($filledEtfs -join '、') 用新資料重生報表，其他 ETF 固定在發布當時的資料日期。"
            )
            if ($archivePruned) { $body += "repo 資料庫已清到 $($archive.pruned_before)：刪除 $prunedRows，較早的已存在本機封存檔。" }
        }
        $failedNotes = @()
        foreach ($run in $runs) {
            if (@($run.Result.missing).Count -gt 0) { $body += "$($run.Label) 來源查不到、沒有補的日子：$(@($run.Result.missing) -join '、')" }
            if ($run.ExitCode -ne 0) {
                $body += "注意：$($run.Label) 的回補腳本回報失敗（$($run.Result.message)），見開發機的紀錄。"
                $failedNotes += "$($run.Label)：$($run.Result.message)"
            }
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
            if ($failedNotes.Count -gt 0) { throw "資料已推上去，但有回補腳本回報失敗：$($failedNotes -join '；')" }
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
# 觸發當晚的後備班次（Daily ETF Scraper，mode=backup）：GitHub 的 schedule 常常晚十幾個小時，當晚的後備由這裡送。
# 這一次有沒有補到資料、回補有沒有失敗都照條件觸發；要不要重抓由工作流程的守衛決定。
# 條件不成立時不寫紀錄（19:10 那一次每天都不成立）。這一段出任何錯都只記下來、讓結束碼變成 1，不讓例外跑出去。
if ($canDispatch -and -not $NoPush -and -not $NoDispatch) {
    try {
        # 時間一律用 UTC 判斷。MEGAFILL_NOW_UTC 只給測試用：代替現在的時間，例如 2026-12-16T14:10:00（秒可以省略，結尾可以帶 Z）
        $nowUtc = [datetime]::UtcNow
        if ($env:MEGAFILL_NOW_UTC) {
            $isoFormats = [string[]]@('yyyy-MM-ddTHH:mmK', 'yyyy-MM-ddTHH:mm:ssK', 'yyyy-MM-ddTHH:mm:ss.FFFFFFFK')
            $asUtc = [System.Globalization.DateTimeStyles]'AssumeUniversal, AdjustToUniversal'
            if (-not [datetime]::TryParseExact($env:MEGAFILL_NOW_UTC, $isoFormats, [cultureinfo]::InvariantCulture, $asUtc, [ref]$nowUtc)) {
                throw "MEGAFILL_NOW_UTC 不是 ISO 格式的 UTC 時間（例如 2026-12-16T14:10:00）：$($env:MEGAFILL_NOW_UTC)"
            }
        }
        # UTC 13:00 以後＝台北 21:00 以後，也就是每天 22:10 那一次
        if ($nowUtc.Hour -ge 13) {
            $todayUtc = $nowUtc.ToString('yyyy-MM-dd', [cultureinfo]::InvariantCulture)
            # 一個 UTC 日最多觸發一次：狀態檔記的是上一次觸發成功的 UTC 日期。還沒有這個檔＝沒觸發過
            $dispatchStateFile = Join-Path $logDir 'last-backup-dispatch.txt'
            $lastDispatch = if (Test-Path $dispatchStateFile) { "$(Get-Content $dispatchStateFile -Raw -Encoding utf8)".Trim() } else { '' }
            if ($lastDispatch -ne $todayUtc) {
                $dispatchOutput = & gh workflow run daily-scraper.yml --repo SheenArtem/TWActiveETFCrawler --ref main -f mode=backup 2>&1
                $dispatchExit = $LASTEXITCODE
                if ($dispatchExit -ne 0) { throw "gh 結束碼 ${dispatchExit}：$($dispatchOutput -join ' | ')" }
                try {
                    Set-Content -Path $dispatchStateFile -Value $todayUtc -Encoding utf8
                } catch {
                    # 已經觸發了，只是沒記下來：照實寫兩行，不要讓紀錄看起來像沒觸發
                    $exitCode = 1
                    Write-Log "!! 狀態檔 $dispatchStateFile 寫不進去，今天再跑一次會重複觸發：$($_.Exception.Message)"
                }
                Write-Log '已觸發後備班次（daily-scraper.yml，mode=backup）'
            }
        }
    } catch {
        # 沒觸發成功就不寫狀態檔：同一個 UTC 日再跑一次（手動，或排了更晚的時間）還會再試。
        # 連紀錄都寫不進去時也不讓例外跑出去：結束碼已經是 1
        $exitCode = 1
        try { Write-Log "!! 觸發後備班次失敗：$($_.Exception.Message)" } catch { }
    }
}
exit $exitCode
