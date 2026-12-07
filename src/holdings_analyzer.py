"""
成分股變動分析模組
"""
from collections import defaultdict
from statistics import median
from typing import List, Dict, Any, Optional
from dataclasses import dataclass
from loguru import logger

from .stock_markets import lot_unit

# 除權調整（配股、分割等）的判定門檻。規則與門檻的由來見 .ai/guides/share-adjustments.md，
# 已用官方除權清單對過整段歷史，不要個別調整。
ADJUSTMENT_TOLERANCE_SHARES = 2         # 同比例的容許誤差（股）：各投信各自捨入
ADJUSTMENT_MIN_RATIO_CHANGE = 0.001     # |比例 − 1| 至少這麼大
ADJUSTMENT_SPLIT_RATIO = 1.5            # 比例 ≥ 1.5 或 ≤ 1/1.5 時，整張的變動可改用權重判定
ADJUSTMENT_MIN_WEIGHT = 0.05            # 參與權重判定的成員，前後權重都要至少這麼大（%）
ADJUSTMENT_WEIGHT_RANGE = (0.8, 1.25)   # 新權重／原權重的中位數落在這裡＝市值占比沒變


def _format_lots(shares: Optional[int], lots: Optional[float], *, grouped: bool = False) -> str:
    """從原始股數顯示到 0.001 張。沿用文字欄的兩位小數及 Markdown 增減欄的千分位。"""
    if shares is None:
        shares = round(lots * 1000)
    whole, remainder = divmod(abs(shares), 1000)
    fraction = f"{remainder:03d}".rstrip("0")
    if not grouped:
        fraction = fraction.ljust(2, "0")
    number = f"{whole:,}" if grouped else str(whole)
    sign = "-" if shares < 0 else ""
    return f"{sign}{number}" + (f".{fraction}" if fraction else "")


def _format_ratio(ratio: float) -> str:
    """除權調整的比例：最多 6 位小數、去掉尾端的 0，例如 ×1.04、×2.982795、×10。"""
    return f"×{ratio:.6f}".rstrip("0").rstrip(".")


@dataclass
class HoldingChange:
    """持股變動記錄"""
    change_type: str  # ADDED, REMOVED, SHARES_UP, SHARES_DOWN, ADJUSTED（除權調整）
    stock_code: str
    stock_name: str
    
    # 股數相關（股）
    old_shares: Optional[int] = None
    new_shares: Optional[int] = None
    shares_diff: Optional[int] = None
    
    # 張數相關（1張 = 1000股）
    old_lots: Optional[float] = None
    new_lots: Optional[float] = None
    lots_diff: Optional[float] = None

    # 除權調整（配股、分割等）的比例。ADJUSTED 是純調整；「除權後再買賣」仍是 SHARES_UP／SHARES_DOWN，
    # 但 old_* 與 *_diff 改以調整後基準計，調整前的原持股另存在 unadjusted_old_*。
    adjustment_ratio: Optional[float] = None
    unadjusted_old_shares: Optional[int] = None
    unadjusted_old_lots: Optional[float] = None

    @property
    def increased(self) -> bool:
        """以股數判定增減方向，兼容只提供張數的舊呼叫。"""
        return (self.shares_diff if self.shares_diff is not None else self.lots_diff) > 0


class HoldingsAnalyzer:
    """持股變動分析器"""
    
    def __init__(self, db, adjustment_db=None):
        """
        初始化分析器
        
        Args:
            db: 資料庫實例
            adjustment_db: 除權調整判定（_share_adjustments）讀的資料庫，預設與 db 相同；各檔的變動列一律讀 db。
                重生已發布的報表時，db 是各檔只放到發布時資料日期的暫存 DB，判定改讀來源 DB 的現況，
                同一資料日晚到的別檔資料才看得到（見 scripts/pinned_reports.py）。
        """
        self.db = db
        self.adjustment_db = adjustment_db or db
    
    @staticmethod
    def shares_to_lots(shares: int) -> float:
        """
        將股數轉換為張數
        
        Args:
            shares: 股數
            
        Returns:
            float: 張數（保留兩位小數）
        """
        return round(shares / 1000, 2) if shares else 0.0
    
    def compare_holdings(
        self, 
        yesterday_holdings: List[Dict[str, Any]], 
        today_holdings: List[Dict[str, Any]]
    ) -> List[HoldingChange]:
        """
        比較兩日持股，找出變動
        
        Args:
            yesterday_holdings: 昨日持股列表
            today_holdings: 今日持股列表
            
        Returns:
            List[HoldingChange]: 變動列表
        """
        # 建立字典方便查詢
        yesterday_stocks = {h['stock_code']: h for h in yesterday_holdings}
        today_stocks = {h['stock_code']: h for h in today_holdings}
        
        changes = []
        
        # 1. 檢測新增成分股
        for code in today_stocks:
            if code not in yesterday_stocks:
                holding = today_stocks[code]
                lots = self.shares_to_lots(holding.get('shares', 0))
                
                changes.append(HoldingChange(
                    change_type='ADDED',
                    stock_code=code,
                    stock_name=holding.get('stock_name', ''),
                    new_shares=holding.get('shares', 0),
                    new_lots=lots
                ))
        
        # 2. 檢測移除成分股
        for code in yesterday_stocks:
            if code not in today_stocks:
                holding = yesterday_stocks[code]
                lots = self.shares_to_lots(holding.get('shares', 0))
                
                changes.append(HoldingChange(
                    change_type='REMOVED',
                    stock_code=code,
                    stock_name=holding.get('stock_name', ''),
                    old_shares=holding.get('shares', 0),
                    old_lots=lots
                ))
        
        # 3. 檢測股數變動
        for code in yesterday_stocks:
            if code in today_stocks:
                old_holding = yesterday_stocks[code]
                new_holding = today_stocks[code]
                
                old_shares = old_holding.get('shares', 0)
                new_shares = new_holding.get('shares', 0)
                shares_diff = new_shares - old_shares
                
                old_lots = self.shares_to_lots(old_shares)
                new_lots = self.shares_to_lots(new_shares)
                lots_diff = new_lots - old_lots
                
                # 只要股數有任何變化就記錄（包括1股的變化）
                if shares_diff != 0:
                    change_type = 'SHARES_UP' if shares_diff > 0 else 'SHARES_DOWN'
                    
                    changes.append(HoldingChange(
                        change_type=change_type,
                        stock_code=code,
                        stock_name=new_holding.get('stock_name', ''),
                        old_shares=old_shares,
                        new_shares=new_shares,
                        shares_diff=shares_diff,
                        old_lots=old_lots,
                        new_lots=new_lots,
                        lots_diff=lots_diff
                    ))
        
        return changes
    
    def detect_changes(self, etf_code: str, current_date: str) -> Optional[List[HoldingChange]]:
        """
        偵測特定ETF在指定日期的變動
        
        配股、分割造成的股數變動改標為除權調整（ADJUSTED），判定見 _share_adjustments()。

        Args:
            etf_code: ETF代碼
            current_date: 當前日期 (YYYY-MM-DD)
            
        Returns:
            List[HoldingChange] or None: 變動列表，若無前一日資料則返回 None
        """
        return self._detect_changes(etf_code, current_date, {})

    def _detect_changes(self, etf_code: str, current_date: str,
                        adjustments: Dict[str, Dict[str, tuple]]) -> Optional[List[HoldingChange]]:
        """detect_changes() 的本體。adjustments：這次呼叫裡已算過的各資料日除權調整判定，同一資料日只算一次。"""
        # 取得前一個交易日
        previous_date = self.db.get_previous_trading_date(current_date, etf_code)
        
        if not previous_date:
            logger.debug(f"No previous data found for {etf_code} before {current_date}")
            return None
        
        # 取得兩日的持股明細
        yesterday_holdings = self.db.get_holdings_by_date(previous_date, etf_code)
        today_holdings = self.db.get_holdings_by_date(current_date, etf_code)
        
        if not today_holdings:
            logger.warning(f"No holdings found for {etf_code} on {current_date}")
            return None
        
        # 比較變動
        changes = self.compare_holdings(yesterday_holdings, today_holdings)
        if changes:
            if current_date not in adjustments:
                adjustments[current_date] = self._share_adjustments(current_date)
            self._apply_share_adjustments(etf_code, changes, adjustments[current_date])
        
        return changes if changes else None
    
    def detect_changes_batch(self, etf_codes: List[str], current_date: str) -> Dict[str, List[HoldingChange]]:
        """
        偵測指定列表中 ETF 的變動，逐檔取各自最新可得的資料日期

        各家投信的資料日期天然不同步（當日 PCF 的發布時間各家不同），加上寫入層的
        日期錯位防護會擋掉來源未更新的當日資料，所以 current_date 那天本來就不會每檔
        ETF 都有資料。若一律用 current_date 去比對，detect_changes() 會在「當日無持股」
        那個分支直接跳過，落後一天的 ETF 就永遠不會出現在變動報表裡。
        持股總覽已在 ReportManager 逐檔回退，這裡是另一半。

        代價：來源某天沒有前進時（歷史模擬中信 8 次、富邦 3 次），這裡會以同一個資料日期
        再回一次同樣的變動。報表不會重列它們：ReportManager.generate_all_reports() 會拿上一份
        報表的資料日期比對，把沒有新資料的 ETF 改列在「今日沒有新資料」（find_stale_etfs）。

        Args:
            etf_codes: ETF 代碼列表
            current_date: 報表日期，作為上限（不會取到晚於這天的資料）

        Returns:
            Dict[str, List[HoldingChange]]: ETF代碼 -> 變動列表的字典
        """
        all_changes = {}
        adjustments = {}  # 除權調整判定：同一批次裡同一個資料日只算一次，不留到下一次呼叫

        for etf_code in etf_codes:
            # 上限之前完全沒有資料的 ETF 直接跳過
            etf_date = self.db.get_latest_date_on_or_before(etf_code, current_date)
            if not etf_date:
                continue

            changes = self._detect_changes(etf_code, etf_date, adjustments)

            if changes:
                all_changes[etf_code] = changes

        return all_changes

    def detect_all_changes(self, current_date: str) -> Dict[str, List[HoldingChange]]:
        """
        偵測所有ETF在指定日期的變動
        
        Args:
            current_date: 當前日期 (YYYY-MM-DD)
            
        Returns:
            Dict[str, List[HoldingChange]]: ETF代碼 -> 變動列表的字典
        """
        # 取得所有有資料的ETF
        etfs = self.db.get_active_etfs()
        etf_codes = [etf['etf_code'] for etf in etfs]
        
        return self.detect_changes_batch(etf_codes, current_date)
    
    def _share_adjustments(self, date: str) -> Dict[str, tuple]:
        """
        資料日 date 的除權調整判定（配股、分割等）：同一資料日、兩家以上投信的 ETF 以相同比例變動。

        只用 adjustment_db 當下的內容（不連外、不讀價格）。參與者是在 date 有持股快照、而且在自己的前一個資料日
        也持有該股的 ETF，兩邊股數都大於 0。規則與門檻的由來見 .ai/guides/share-adjustments.md。

        Returns:
            Dict[str, tuple]: 判定成立的股票 -> (比例, 同比例的 ETF 集合, 參與的 ETF 集合)
        """
        issuers = {e['etf_code']: (e.get('issuer') or '').strip() for e in self.adjustment_db.get_active_etfs()}
        current = defaultdict(dict)
        for row in self.adjustment_db.get_holdings_by_date(date):
            current[row['etf_code']][row['stock_code']] = row
        holders = defaultdict(list)  # 股票 -> [(ETF, 原股數, 新股數, 原權重, 新權重)]
        for etf_code, today in current.items():
            previous_date = self.adjustment_db.get_previous_trading_date(date, etf_code)
            if not previous_date:
                continue
            for old in self.adjustment_db.get_holdings_by_date(previous_date, etf_code):
                new = today.get(old['stock_code'])
                if new and (old.get('shares') or 0) > 0 and (new.get('shares') or 0) > 0:
                    holders[old['stock_code']].append(
                        (etf_code, old['shares'], new['shares'], old.get('weight'), new.get('weight')))

        adjustments = {}
        for stock_code, group in holders.items():
            # 有變的依「原股數由大到小、ETF 代號」逐一當基準，取同比例成員最多的一組（同數取先出現的基準）
            moved = sorted((h for h in group if h[2] != h[1]), key=lambda h: (-h[1], h[0]))
            family, ratio = [], None
            for _, old_shares, new_shares, _, _ in moved:
                candidate = new_shares / old_shares
                members = [h for h in moved if abs(h[2] - h[1] * candidate) <= ADJUSTMENT_TOLERANCE_SHARES]
                if len(members) > len(family):
                    family, ratio = members, candidate
            if (len(family) < 2
                    or len({issuers.get(h[0], '') for h in family} - {''}) < 2
                    or abs(ratio - 1) < ADJUSTMENT_MIN_RATIO_CHANGE
                    or 2 * len(family) < len(group)):
                continue
            # 至少一檔的增減不是整張；或是大比例的整張變動、但市值占比沒變（整數倍分割）
            if not any((h[2] - h[1]) % 1000 for h in family):
                if 1 / ADJUSTMENT_SPLIT_RATIO < ratio < ADJUSTMENT_SPLIT_RATIO:
                    continue
                weights = [h[4] / h[3] for h in family
                           if (h[3] or 0) >= ADJUSTMENT_MIN_WEIGHT and (h[4] or 0) >= ADJUSTMENT_MIN_WEIGHT]
                low, high = ADJUSTMENT_WEIGHT_RANGE
                if len(weights) < 2 or not low <= median(weights) <= high:
                    continue
            adjustments[stock_code] = (ratio, {h[0] for h in family}, {h[0] for h in group})
        return adjustments

    def _apply_share_adjustments(self, etf_code: str, changes: List[HoldingChange],
                                 adjustments: Dict[str, tuple]) -> None:
        """
        依 _share_adjustments() 的判定改寫 etf_code 的股數變動（就地修改）。

        同比例的改標 ADJUSTED。其餘有變的，若「本期 − round(原股數 × 比例)」是整張數（誤差 2 股內），
        視為除權調整後再買賣：比較基準改成「本期 − 整張數」，增減量是那個整張數；不符合的維持原樣。
        股數沒變的本來就沒有變動列，不替它們算差額（它們可能前一天就調整過了）。
        """
        for change in changes:
            found = adjustments.get(change.stock_code)
            if change.change_type not in ('SHARES_UP', 'SHARES_DOWN') or not found or etf_code not in found[2]:
                continue
            ratio, family, _ = found
            if etf_code in family:
                change.change_type, change.adjustment_ratio = 'ADJUSTED', ratio
                continue
            remainder = change.new_shares - round(change.old_shares * ratio)
            traded = round(remainder / 1000) * 1000
            if traded and abs(remainder - traded) <= ADJUSTMENT_TOLERANCE_SHARES:
                change.unadjusted_old_shares, change.unadjusted_old_lots = change.old_shares, change.old_lots
                change.old_shares = change.new_shares - traded
                change.old_lots = self.shares_to_lots(change.old_shares)
                change.shares_diff = traded
                change.lots_diff = change.new_lots - change.old_lots
                change.change_type = 'SHARES_UP' if traded > 0 else 'SHARES_DOWN'
                change.adjustment_ratio = ratio
    
    @staticmethod
    def _stale_lines(stale_etfs: Optional[List[dict]]) -> List[str]:
        """「今日沒有新資料的 ETF」的文字列（純文字報告用）；沒有就回空串列。"""
        if not stale_etfs:
            return []
        lines = [f"今日沒有新資料的 ETF ({len(stale_etfs)})，變動不重複列出:"]
        for i, etf in enumerate(stale_etfs):
            prefix = "├─" if i < len(stale_etfs) - 1 else "└─"
            lines.append(
                f"  {prefix} {etf['etf_code']} {etf['etf_name']}：資料日期 {etf['data_date']}"
                f"（落後 {etf['trading_days_behind']} 個交易日）"
            )
        lines.append("")
        return lines

    @staticmethod
    def _rebased_note(change: HoldingChange, unit: str, grouped: bool = False) -> str:
        """除權後再買賣的列：註明已排除除權調整（比例與調整前的原持股）；其他列回空字串。"""
        if change.adjustment_ratio is None or change.change_type == 'ADJUSTED':
            return ""
        original = _format_lots(change.unadjusted_old_shares, change.unadjusted_old_lots, grouped=grouped)
        return f"（已排除除權調整 {_format_ratio(change.adjustment_ratio)}，調整前 {original}{unit}）"

    def generate_report(self, changes_dict: Dict[str, List[HoldingChange]], date: str,
                        stale_etfs: Optional[List[dict]] = None, empty_note: Optional[str] = None) -> str:
        """
        生成變動報告

        Args:
            changes_dict: ETF代碼 -> 變動列表的字典
            date: 報告日期
            stale_etfs: 自上一份報表以來沒有新資料的 ETF（ReportManager.find_stale_etfs 的回傳值）

        Returns:
            str: 格式化的報告文字
        """
        if not changes_dict:
            return "\n".join([f"\n=== {date} ETF成分股變動報告 ===\n", empty_note or "無變動", ""] + self._stale_lines(stale_etfs))

        report_lines = [
            f"\n{'='*60}",
            f"=== {date} ETF成分股變動報告 ===",
            f"{'='*60}\n"
        ]
        
        total_changes = 0
        total_adjusted = adjusted_only = 0  # 除權調整（配股、分割）不計入變動筆數與 ETF 數
        
        for etf_code, changes in sorted(changes_dict.items()):
            # 取得ETF名稱
            etf_info = self.db.get_active_etfs()
            etf_name = next((e['etf_name'] for e in etf_info if e['etf_code'] == etf_code), etf_code)
            
            report_lines.append(f"【{etf_code} - {etf_name}】")
            
            # 分類變動
            added = [c for c in changes if c.change_type == 'ADDED']
            removed = [c for c in changes if c.change_type == 'REMOVED']
            modified = [c for c in changes if c.change_type not in ['ADDED', 'REMOVED', 'ADJUSTED']]
            adjusted = [c for c in changes if c.change_type == 'ADJUSTED']
            
            # 新增成分股
            if added:
                report_lines.append(f"  新增成分股 ({len(added)}):")
                for i, change in enumerate(added):
                    prefix = "├─" if i < len(added) - 1 else "└─"
                    report_lines.append(
                        f"    {prefix} {change.stock_code} {change.stock_name} "
                        f"(持股: {_format_lots(change.new_shares, change.new_lots)}{lot_unit(change.stock_code)})"
                    )
                report_lines.append("")
            
            # 移除成分股
            if removed:
                report_lines.append(f"  移除成分股 ({len(removed)}):")
                for i, change in enumerate(removed):
                    prefix = "├─" if i < len(removed) - 1 else "└─"
                    report_lines.append(
                        f"    {prefix} {change.stock_code} {change.stock_name} "
                        f"(昨日持股: {_format_lots(change.old_shares, change.old_lots)}{lot_unit(change.stock_code)})"
                    )
                report_lines.append("")
            
            # 持股變動
            if modified:
                report_lines.append(f"  持股變動 ({len(modified)}):")
                for i, change in enumerate(modified):
                    prefix = "├─" if i < len(modified) - 1 else "└─"
                    
                    # 持股變動（台股「張」、海外成分股「千股」，見 src/stock_markets.py）
                    lots_arrow = "▲" if change.increased else "▼"
                    unit = lot_unit(change.stock_code)
                    before = _format_lots(change.old_shares, change.old_lots)
                    after = _format_lots(change.new_shares, change.new_lots)
                    delta = _format_lots(change.shares_diff, change.lots_diff).removeprefix("-")
                    report_lines.append(
                        f"    {prefix} {change.stock_code} {change.stock_name} "
                        f"持股: {before}{unit} → {after}{unit} ({lots_arrow}{delta}{unit})"
                        + self._rebased_note(change, unit)
                    )
                
                report_lines.append("")
            
            # 除權調整（配股、分割）：不是買賣，另列且不計入變動筆數
            if adjusted:
                report_lines.append(f"  除權調整 ({len(adjusted)}，不計入增減):")
                for i, change in enumerate(adjusted):
                    prefix = "├─" if i < len(adjusted) - 1 else "└─"
                    unit = lot_unit(change.stock_code)
                    before = _format_lots(change.old_shares, change.old_lots)
                    after = _format_lots(change.new_shares, change.new_lots)
                    report_lines.append(
                        f"    {prefix} {change.stock_code} {change.stock_name} "
                        f"持股: {before}{unit} → {after}{unit} ({_format_ratio(change.adjustment_ratio)})"
                    )
                report_lines.append("")

            total_changes += len(changes) - len(adjusted)
            total_adjusted += len(adjusted)
            adjusted_only += bool(adjusted) and len(adjusted) == len(changes)
        
        report_lines.extend(self._stale_lines(stale_etfs))

        # 總結
        report_lines.append(f"總計：處理 {len(changes_dict) - adjusted_only} 個ETF，發現 {total_changes} 筆變動"
                            + (f"；另有 {total_adjusted} 筆除權調整，不計入變動" if total_adjusted else ""))
        report_lines.append(f"{'='*60}\n")

        return "\n".join(report_lines)

    @staticmethod
    def _stale_markdown(stale_etfs: Optional[List[dict]]) -> List[str]:
        """「今日沒有新資料的 ETF」的 Markdown 區塊；沒有就回空串列。"""
        if not stale_etfs:
            return []
        lines = [
            "### ⚠️ 今日沒有新資料的 ETF\n",
            "這些 ETF 的來源自上一份報表以來沒有更新，持股停在所列日期，變動不重複列出。\n",
            "| ETF | 名稱 | 資料日期 | 落後交易日 |",
            "|-----|------|----------|-----------|",
        ]
        for etf in stale_etfs:
            lines.append(
                f"| {etf['etf_code']} | {etf['etf_name']} | {etf['data_date']} | {etf['trading_days_behind']} |"
            )
        lines.append("")
        return lines

    def generate_markdown_report(self, changes_dict: Dict[str, List[HoldingChange]], date: str,
                                 stale_etfs: Optional[List[dict]] = None, empty_note: Optional[str] = None) -> str:
        """
        生成 Markdown 格式的變動報告（提案 A：簡潔列表式）

        Args:
            changes_dict: ETF代碼 -> 變動列表的字典
            date: 報告日期
            stale_etfs: 自上一份報表以來沒有新資料的 ETF（ReportManager.find_stale_etfs 的回傳值）

        Returns:
            str: Markdown 格式的報告
        """
        from datetime import datetime, timedelta

        if not changes_dict:
            return "\n".join(
                [f"# ETF 持股變動追蹤 📊\n\n> 最後更新：{date}\n\n## {date} 變動摘要\n\n**{empty_note or '本日無變動'}**\n"]
                + self._stale_markdown(stale_etfs)
            )

        # 除權調整（配股、分割）不計入變動筆數與 ETF 數
        total_adjusted = sum(c.change_type == 'ADJUSTED' for changes in changes_dict.values() for c in changes)
        total_changes = sum(len(changes) for changes in changes_dict.values()) - total_adjusted
        adjusted_only = sum(bool(changes) and all(c.change_type == 'ADJUSTED' for c in changes)
                            for changes in changes_dict.values())
        # 台北时间 (UTC+8)
        current_time = (datetime.utcnow() + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M:%S')
        
        md_lines = [
            "# ETF 持股變動追蹤 📊\n",
            f"> 最後更新：{current_time}\n",
            f"## {date} 變動摘要\n",
            f"**本日共 {len(changes_dict) - adjusted_only} 檔 ETF 發生 {total_changes} 筆變動**"
            + (f"（另有 {total_adjusted} 筆除權調整，不計入）" if total_adjusted else "") + "\n"
        ]
        
        for etf_code, changes in sorted(changes_dict.items()):
            # 取得ETF名稱
            etf_info = self.db.get_active_etfs()
            etf_name = next((e['etf_name'] for e in etf_info if e['etf_code'] == etf_code), etf_code)
            
            # 分類變動
            added = [c for c in changes if c.change_type == 'ADDED']
            removed = [c for c in changes if c.change_type == 'REMOVED']
            modified = [c for c in changes if c.change_type not in ['ADDED', 'REMOVED', 'ADJUSTED']]
            adjusted = [c for c in changes if c.change_type == 'ADJUSTED']
            
            # 使用折疊區塊
            md_lines.append(f'<details open>')
            adjusted_note = f"，{len(adjusted)} 筆除權調整" if adjusted else ""
            md_lines.append(f'<summary><b>{etf_code}</b> {etf_name} ({len(changes) - len(adjusted)} 筆變動{adjusted_note})</summary>\n')
            
            # 新增成分股
            if added:
                md_lines.append("### ➕ 新增成分股\n")
                md_lines.append("| 股票代碼 | 股票名稱 | 持股 |")
                md_lines.append("|---------|---------|---------|")
                for change in added:
                    lots = _format_lots(change.new_shares, change.new_lots)
                    md_lines.append(f"| {change.stock_code} | {change.stock_name} | {lots}{lot_unit(change.stock_code)} |")
                md_lines.append("")
            
            # 移除成分股
            if removed:
                md_lines.append("### ➖ 移除成分股\n")
                md_lines.append("| 股票代碼 | 股票名稱 | 原持股 |")
                md_lines.append("|---------|---------|----------|")
                for change in removed:
                    lots = _format_lots(change.old_shares, change.old_lots)
                    md_lines.append(f"| {change.stock_code} | {change.stock_name} | {lots}{lot_unit(change.stock_code)} |")
                md_lines.append("")
            
            # 持股變動
            if modified:
                md_lines.append("### 📊 持股變動\n")
                md_lines.append("| 股票代碼 | 股票名稱 | 變動 | 原持股 | 新持股 | 增減 |")
                md_lines.append("|---------|---------|-----|--------|--------|------|")
                for change in modified:
                    emoji, sign = ("📈", "+") if change.increased else ("📉", "")
                    unit = lot_unit(change.stock_code)
                    before = _format_lots(change.old_shares, change.old_lots, grouped=True)
                    after = _format_lots(change.new_shares, change.new_lots, grouped=True)
                    delta = _format_lots(change.shares_diff, change.lots_diff, grouped=True)
                    md_lines.append(
                        f"| {change.stock_code} | {change.stock_name} | {emoji} | "
                        f"{before}{unit}{self._rebased_note(change, unit, grouped=True)} | {after}{unit} | {sign}{delta}{unit} |"
                    )
                md_lines.append("")
            
            # 除權調整（配股、分割）：不是買賣，另列且不計入變動筆數
            if adjusted:
                md_lines.append("### 🔄 除權調整（不計入增減）\n")
                md_lines.append("| 股票代碼 | 股票名稱 | 原持股 | 新持股 | 比例 |")
                md_lines.append("|---------|---------|--------|--------|------|")
                for change in adjusted:
                    unit = lot_unit(change.stock_code)
                    before = _format_lots(change.old_shares, change.old_lots, grouped=True)
                    after = _format_lots(change.new_shares, change.new_lots, grouped=True)
                    md_lines.append(
                        f"| {change.stock_code} | {change.stock_name} | {before}{unit} | {after}{unit} | "
                        f"{_format_ratio(change.adjustment_ratio)} |"
                    )
                md_lines.append("")
            
            md_lines.append("</details>\n")

        md_lines.extend(self._stale_markdown(stale_etfs))

        # 添加說明
        md_lines.append("---\n")
        md_lines.append("### 📝 說明\n")
        md_lines.append("- 📈 表示持股增加\n")
        md_lines.append("- 📉 表示持股減少\n")
        if total_adjusted:
            md_lines.append("- 🔄 除權調整：同一資料日有兩家以上投信的 ETF 以相同比例變動（配股、分割等），"
                            "判定為股數調整，不計入增持、減持與變動筆數\n")
        md_lines.append("- 海外成分股（代號含 Bloomberg 市場後綴，如 `SNDK US`）以「千股」計，1 千股＝1000 股\n")
        md_lines.append("- 資料來源：各投信公司官網\n")
        md_lines.append(f"- 報告生成時間：{current_time}\n")
        
        return "\n".join(md_lines)
