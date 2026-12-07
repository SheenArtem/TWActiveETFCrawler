"""
資料庫管理模組
"""
import math
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple
from datetime import datetime
from urllib.parse import quote
from loguru import logger

from .stock_names import canonical_name
from .config import REJECT_DUPLICATE_OF_PREVIOUS_DAY
from .fund_net_assets import FUND_NET_ASSETS_KEY

# 基金規模（fund_assets）寫入前的把關：基金淨資產價值的合理範圍（元），以及與較早一筆的比值上限。
# 較早那筆超過 FUND_ASSETS_COMPARE_DAYS 個日曆天就不比，避免一筆壞值把之後永久擋住。
FUND_ASSETS_MIN = 1e7
FUND_ASSETS_MAX = 1e13
FUND_ASSETS_COMPARE_DAYS = 7
FUND_ASSETS_MAX_RATIO = 3.0


class Database:
    """SQLite 資料庫管理類別"""
    
    def __init__(self, db_path: str, read_only: bool = False):
        """
        初始化資料庫
        
        Args:
            db_path: 資料庫檔案路徑
            read_only: 唯讀開檔：不建目錄、不建表，連線以 SQLite 的 mode=ro 開，檔案的位元組不會被改動
                （連 fund_assets 表都不補建）。讀取方法照常可用，寫入由 SQLite 報錯。
        """
        self.db_path = Path(db_path)
        self.read_only = read_only
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._init_database()
    
    def _init_database(self):
        """初始化資料庫表格"""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # 建立 ETF 清單表
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS etf_list (
                etf_code TEXT PRIMARY KEY,
                etf_name TEXT,
                issuer TEXT,
                listing_date TEXT,
                last_updated TEXT
            )
        """)
        
        # 建立持股明細表
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS holdings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                etf_code TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT,
                shares INTEGER,
                market_value REAL,
                weight REAL,
                date TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(etf_code, stock_code, date)
            )
        """)
        
        # 建立索引以加速查詢
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_holdings_etf_code 
            ON holdings(etf_code)
        """)
        
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_holdings_date 
            ON holdings(date)
        """)
        
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_holdings_etf_date 
            ON holdings(etf_code, date)
        """)
        
        # 建立基金規模表：申購買回清單上的基金淨資產價值（元），date 與同一份揭露的持股資料日期相同
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS fund_assets (
                etf_code TEXT NOT NULL,
                date TEXT NOT NULL,
                net_assets REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (etf_code, date)
            )
        """)
        
        conn.commit()
        conn.close()
        
        logger.info(f"Database initialized at {self.db_path}")
    
    def get_connection(self) -> sqlite3.Connection:
        """獲取資料庫連線（唯讀時以 SQLite URI 的 mode=ro 開檔）"""
        if self.read_only:
            return sqlite3.connect(f"file:{quote(self.db_path.resolve().as_posix())}?mode=ro", uri=True)
        return sqlite3.connect(self.db_path)
    
    def insert_etf_list(self, etf_list: List[Dict[str, Any]]):
        """
        插入或更新 ETF 清單
        
        Args:
            etf_list: ETF 清單，每個項目包含 etf_code, etf_name 等欄位
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        
        for etf in etf_list:
            cursor.execute("""
                INSERT OR REPLACE INTO etf_list 
                (etf_code, etf_name, issuer, listing_date, last_updated)
                VALUES (?, ?, ?, ?, ?)
            """, (
                etf.get('etf_code'),
                etf.get('etf_name'),
                etf.get('issuer', ''),
                etf.get('listing_date', ''),
                current_time
            ))
        
        conn.commit()
        conn.close()
        
        logger.info(f"Inserted/Updated {len(etf_list)} ETFs")
    
    @staticmethod
    def _holdings_fingerprint(rows) -> Set[Tuple[str, int, float]]:
        """
        建立持股指紋：{(股票代號, 股數, 權重)} 的集合。

        用 set 而非 list，避免排序差異或重複列造成假性不同；
        權重取到小數 4 位，容忍浮點表示誤差。
        """
        fingerprint = set()
        for stock_code, shares, weight in rows:
            fingerprint.add((
                str(stock_code),
                int(shares or 0),
                round(float(weight or 0), 4),
            ))
        return fingerprint

    def _previous_trading_date(self, cursor, etf_code: str, date: str) -> Optional[str]:
        """取該 ETF 在 date 之前、最近一個有資料的交易日"""
        cursor.execute(
            "SELECT MAX(date) FROM holdings WHERE etf_code=? AND date<?",
            (etf_code, date),
        )
        row = cursor.fetchone()
        return row[0] if row and row[0] else None

    def _duplicates_previous_day(
        self, cursor, etf_code: str, date: str, incoming_rows
    ) -> Tuple[bool, Optional[str]]:
        """
        判斷待寫入的持股是否與前一交易日逐列完全相同。

        Returns:
            (是否重複, 前一交易日)。無前一交易日或前一日無資料時回傳 (False, prev)。
        """
        prev_date = self._previous_trading_date(cursor, etf_code, date)
        if not prev_date:
            return False, None

        cursor.execute(
            "SELECT stock_code, shares, weight FROM holdings WHERE etf_code=? AND date=?",
            (etf_code, prev_date),
        )
        previous = self._holdings_fingerprint(cursor.fetchall())
        if not previous:
            return False, prev_date

        return self._holdings_fingerprint(incoming_rows) == previous, prev_date

    def _reject_duplicate_snapshots(
        self, cursor, holdings: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        日期錯位防護：剔除「與前一交易日完全相同」的 (ETF, 日期) 群組。

        投信當日 PCF 尚未發布時，用請求日期當資料日期的 scraper 會把前一日內容
        寫成當日。逐列完全相同即視為來源未更新，不寫入並記錄警告，
        讓當日資料維持缺漏，而非留下假資料。

        **只對「用請求日期」的來源生效。** 若群組內每一列都帶
        `source_dated=True`（scraper 已從來源本身取得資料日期），則跳過防護：
        那種來源不會有錯位，防護對它只會誤擋，而且誤擋無法補救——來源日期
        會往前走（隔天只給隔天的檔案），被擋掉的那天再也抓不回來。
        用請求日期的來源則相反，被擋掉後當天稍後的班次還有機會補上真實資料。

        `source_dated` 由 scraper 在「確實解析到來源日期」時才設 True；
        解析失敗退回請求日期時必須不設或設 False，讓防護繼續攔截備援路徑。

        Returns:
            過濾後的持股列表；未啟用或無重複時原樣回傳。
        """
        grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for holding in holdings:
            grouped[(holding.get('etf_code'), holding.get('date'))].append(holding)

        rejected: Set[Tuple[str, str]] = set()
        for (etf_code, date), rows in grouped.items():
            if not etf_code or not date:
                continue
            # all() 而非 any()：混合來源時保守地繼續防護
            if rows and all(r.get('source_dated') for r in rows):
                logger.debug(
                    f"Skipping duplicate guard for {etf_code} {date}: "
                    f"date came from the source itself"
                )
                continue
            incoming = [
                (r.get('stock_code'), r.get('shares'), r.get('weight')) for r in rows
            ]
            is_duplicate, prev_date = self._duplicates_previous_day(
                cursor, etf_code, date, incoming
            )
            if is_duplicate:
                rejected.add((etf_code, date))
                logger.warning(
                    f"Rejected {etf_code} {date}: {len(rows)} holdings are identical "
                    f"row-for-row to {prev_date}; source has likely not published "
                    f"today's PCF yet. Nothing written for {date}."
                )

        if not rejected:
            return holdings

        return [
            h for h in holdings
            if (h.get('etf_code'), h.get('date')) not in rejected
        ]

    def insert_holdings(self, holdings: List[Dict[str, Any]]):
        """
        插入或更新持股明細

        當同一 ETF、股票、日期的記錄已存在時，會更新為最新資料。
        這允許一天內多次執行爬蟲時能夠更新資料。

        寫入前會執行日期錯位防護（見 _reject_duplicate_snapshots），
        可用環境變數 REJECT_DUPLICATE_OF_PREVIOUS_DAY=False 關閉。

        持股列帶的 fund_net_assets（基金淨資產價值）同時寫進 fund_assets（見 _upsert_fund_assets），
        不影響持股寫入與回傳值。

        Args:
            holdings: 持股明細列表

        Returns:
            int: 新插入或更新的記錄數
        """
        conn = self.get_connection()
        cursor = conn.cursor()

        inserted_count = 0
        updated_count = 0
        written_groups: Set[Tuple[str, str]] = set()

        if REJECT_DUPLICATE_OF_PREVIOUS_DAY and holdings:
            holdings = self._reject_duplicate_snapshots(cursor, holdings)
            if not holdings:
                conn.close()
                return 0

        for holding in holdings:
            try:
                etf_code = holding.get('etf_code')
                stock_code = holding.get('stock_code')
                date = holding.get('date')
                
                # 檢查記錄是否已存在
                cursor.execute("""
                    SELECT shares, weight FROM holdings 
                    WHERE etf_code=? AND stock_code=? AND date=?
                """, (etf_code, stock_code, date))
                
                existing = cursor.fetchone()
                
                # UPSERT：同 (etf, stock, date) 已存在時就地更新數值欄位，
                # 但**保留原 created_at**——它的語意是「該列首次寫入的時間」。
                #
                # 舊寫法 INSERT OR REPLACE 等同 DELETE+INSERT，會把 created_at 蓋成當下，
                # 於是「來源沒更新、重寫同一個資料日期」也被 CI 早退守衛算成今天有進度。
                # source_dated 豁免的來源一多（2026-08-05 第二批轉換後 14/19，
                # 2026-08-09 新增兆豐/凱基/永豐後 17/22、2026-09-03 新增 00988A 後 18/23、
                # 2026-10-27 補齊野村/復華後 22/23，皆已過 70% 門檻），
                # 「全來源停更」的傍晚會誤達標而跳過後備班次，晚發布的
                # 來源（如聯博常在 18-19 點才更新當日檔）那天就永久缺資料。
                # 改成保留 created_at 後，守衛數的是「今天首次寫入的檔數」，
                # 停更重寫不計入，門檻語意恢復正確。
                cursor.execute("""
                    INSERT INTO holdings
                    (etf_code, stock_code, stock_name, shares, market_value, weight, date)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(etf_code, stock_code, date) DO UPDATE SET
                        stock_name=excluded.stock_name,
                        shares=excluded.shares,
                        market_value=excluded.market_value,
                        weight=excluded.weight
                """, (
                    etf_code,
                    stock_code,
                    holding.get('stock_name'),
                    holding.get('shares'),
                    holding.get('market_value'),
                    holding.get('weight'),
                    date
                ))
                written_groups.add((etf_code, date))
                
                if existing:
                    # 記錄已存在，檢查是否有實質變化
                    old_shares, old_weight = existing
                    new_shares = holding.get('shares')
                    new_weight = holding.get('weight', 0)
                    
                    if (old_shares != new_shares or abs(old_weight - new_weight) > 0.01):
                        updated_count += 1
                        logger.debug(f"Updated {etf_code} {stock_code} on {date}: "
                                   f"shares {old_shares}→{new_shares}, "
                                   f"weight {old_weight:.2f}%→{new_weight:.2f}%")
                else:
                    # 新記錄
                    inserted_count += 1
                    
            except sqlite3.Error as e:
                logger.error(f"Error inserting/updating holding: {e}")
        
        self._upsert_fund_assets(cursor, holdings, written_groups)

        conn.commit()
        conn.close()
        
        if updated_count > 0:
            logger.info(f"Inserted {inserted_count} new holdings, "
                       f"Updated {updated_count} existing holdings "
                       f"(total processed: {len(holdings)})")
        else:
            logger.info(f"Inserted {inserted_count} new holdings "
                       f"(total processed: {len(holdings)})")
        
        return inserted_count + updated_count

    def _upsert_fund_assets(
        self, cursor, holdings: List[Dict[str, Any]], written_groups: Set[Tuple[str, str]]
    ) -> None:
        """
        基金規模：把持股列帶的 fund_net_assets（申購買回清單上的基金淨資產價值，元）寫進 fund_assets。

        只寫這次實際寫入的 (ETF, 日期) 群組，被日期錯位防護擋掉的群組不寫。群組內全部沒帶就略過；
        以下情形不寫並記 WARNING：
        - 各列的值不一致（含部分列沒帶）；
        - 不是有限正數、小於 FUND_ASSETS_MIN 或大於 FUND_ASSETS_MAX；
        - 該 ETF 較早一筆（date 小於這次）相距不超過 FUND_ASSETS_COMPARE_DAYS 個日曆天，
          而新舊比值不在 1/FUND_ASSETS_MAX_RATIO～FUND_ASSETS_MAX_RATIO。

        衝突時只更新 net_assets，保留 created_at（首次寫入時間，與 holdings 同一個語意）。
        規模是附帶資料：這裡的任何失敗只記 WARNING，不影響持股寫入與 insert_holdings() 的回傳值。
        """
        grouped: Dict[Tuple[str, str], List[Any]] = defaultdict(list)
        for holding in holdings:
            key = (holding.get('etf_code'), holding.get('date'))
            if key in written_groups:
                grouped[key].append(holding.get(FUND_NET_ASSETS_KEY))

        # 依日期先後寫，同一次寫入多個日期時，較晚的日期能和剛寫入的較早一筆比較
        for (etf_code, date), values in sorted(grouped.items()):
            present = [v for v in values if v is not None]
            if not present:
                continue
            try:
                if len(present) != len(values) or len(set(present)) != 1:
                    logger.warning(
                        f"Fund assets not written for {etf_code} {date}: rows carry inconsistent "
                        f"values ({len(present)}/{len(values)} rows set, {len(set(present))} distinct)"
                    )
                    continue
                value = present[0]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not FUND_ASSETS_MIN <= value <= FUND_ASSETS_MAX):
                    logger.warning(
                        f"Fund assets not written for {etf_code} {date}: {value!r} is not a finite "
                        f"number between {FUND_ASSETS_MIN:.0e} and {FUND_ASSETS_MAX:.0e}"
                    )
                    continue
                cursor.execute(
                    "SELECT date, net_assets FROM fund_assets WHERE etf_code=? AND date<? "
                    "ORDER BY date DESC LIMIT 1",
                    (etf_code, date),
                )
                previous = cursor.fetchone()
                if previous:
                    prev_date, prev_value = previous
                    gap = (datetime.fromisoformat(date) - datetime.fromisoformat(prev_date)).days
                    ratio = value / prev_value
                    if (gap <= FUND_ASSETS_COMPARE_DAYS
                            and not 1 / FUND_ASSETS_MAX_RATIO <= ratio <= FUND_ASSETS_MAX_RATIO):
                        logger.warning(
                            f"Fund assets not written for {etf_code} {date}: {value:,.0f} is "
                            f"{ratio:.2f}x the {prev_date} value {prev_value:,.0f}"
                        )
                        continue
                cursor.execute("""
                    INSERT INTO fund_assets (etf_code, date, net_assets)
                    VALUES (?, ?, ?)
                    ON CONFLICT(etf_code, date) DO UPDATE SET
                        net_assets=excluded.net_assets
                """, (etf_code, date, float(value)))
            except Exception as e:  # 規模是附帶資料，不能讓它擋住持股的 commit
                logger.warning(f"Fund assets not written for {etf_code} {date}: {e}")

    def get_latest_fund_assets(self, on_or_before: str) -> Dict[str, Dict[str, Any]]:
        """
        每檔 ETF 在 on_or_before（含）之前最新的一筆基金規模。

        Args:
            on_or_before: 上限日期 YYYY-MM-DD（含），避免取到晚於報表日期的規模

        Returns:
            {etf_code: {'date': 'YYYY-MM-DD', 'net_assets': float}}；期限內沒有規模的 ETF 不在結果裡
        """
        conn = self.get_connection()
        cursor = conn.cursor()

        cursor.execute("""
            SELECT f.etf_code, f.date, f.net_assets
            FROM fund_assets f
            JOIN (
                SELECT etf_code, MAX(date) AS date FROM fund_assets
                WHERE date <= ? GROUP BY etf_code
            ) latest ON f.etf_code = latest.etf_code AND f.date = latest.date
        """, (on_or_before,))
        result = {
            etf_code: {'date': date, 'net_assets': float(net_assets)}
            for etf_code, date, net_assets in cursor.fetchall()
        }
        conn.close()

        return result
    
    def get_active_etfs(self) -> List[Dict[str, Any]]:
        """
        獲取所有主動式 ETF
        
        Returns:
            List[Dict]: ETF 清單
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT etf_code, etf_name, issuer, listing_date 
            FROM etf_list 
            WHERE etf_code LIKE '%A'
            ORDER BY etf_code
        """)
        
        columns = [desc[0] for desc in cursor.description]
        results = [dict(zip(columns, row)) for row in cursor.fetchall()]
        
        conn.close()
        return results
    
    def get_holdings_by_date(self, date: str, etf_code: str = None) -> List[Dict[str, Any]]:
        """
        獲取指定日期的持股明細
        
        Args:
            date: 日期 (YYYY-MM-DD)
            etf_code: ETF 代碼（可選）
        
        Returns:
            List[Dict]: 持股明細
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        if etf_code:
            cursor.execute("""
                SELECT * FROM holdings 
                WHERE date = ? AND etf_code = ?
                ORDER BY weight DESC
            """, (date, etf_code))
        else:
            cursor.execute("""
                SELECT * FROM holdings 
                WHERE date = ?
                ORDER BY etf_code, weight DESC
            """, (date,))
        
        columns = [desc[0] for desc in cursor.description]
        results = [dict(zip(columns, row)) for row in cursor.fetchall()]

        conn.close()

        # 以代號為主鍵統一台股顯示名稱（各投信原始名稱格式不一）。
        # 此為所有報表輸出讀取持股名稱的單一出口，故在此正規化即可全面套用。
        for row in results:
            row['stock_name'] = canonical_name(
                row.get('stock_code', ''),
                row.get('stock_name', '')
            )

        return results

    def get_latest_date(self, etf_code: str = None) -> str:
        """
        獲取最新的資料日期
        
        Args:
            etf_code: ETF 代碼（可選）
        
        Returns:
            str: 最新日期，若無資料則返回 None
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        if etf_code:
            cursor.execute("""
                SELECT MAX(date) FROM holdings WHERE etf_code = ?
            """, (etf_code,))
        else:
            cursor.execute("SELECT MAX(date) FROM holdings")
        
        result = cursor.fetchone()[0]
        conn.close()

        return result

    def get_latest_date_on_or_before(self, etf_code: str, date: str) -> Optional[str]:
        """
        取某 ETF 在 date（含）之前最新的有資料日期。

        各家投信的資料日期天然不同步：當日 PCF 的發布時間各家不同，早發布的當日就有，
        晚發布的要到收盤後才更新。改用來源日期後，報表日期那天本來就不會每檔 ETF 都有資料，
        用單一日期去撈會讓那些落後一天的 ETF 整檔從報表消失。報表因此改為
        逐檔取各自最新可得的日期（見 ReportManager.generate_all_reports）。

        Args:
            etf_code: ETF 代碼
            date: 上限日期（含），避免取到晚於報表日期的資料

        Returns:
            str: YYYY-MM-DD；該 ETF 在期限內完全沒有資料時回傳 None
        """
        conn = self.get_connection()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT MAX(date) FROM holdings WHERE etf_code=? AND date<=?",
            (etf_code, date),
        )
        result = cursor.fetchone()[0]
        conn.close()

        return result

    def get_previous_trading_date(self, current_date: str, etf_code: str = None) -> str:
        """
        獲取指定日期的前一個交易日
        
        Args:
            current_date: 當前日期 (YYYY-MM-DD)
            etf_code: ETF 代碼（可選）
        
        Returns:
            str: 前一個交易日，若無則返回 None
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        if etf_code:
            cursor.execute("""
                SELECT MAX(date) FROM holdings 
                WHERE date < ? AND etf_code = ?
            """, (current_date, etf_code))
        else:
            cursor.execute("""
                SELECT MAX(date) FROM holdings 
                WHERE date < ?
            """, (current_date,))
        
        result = cursor.fetchone()[0]
        conn.close()
        
        return result
    
    def get_statistics(self) -> Dict[str, Any]:
        """
        獲取資料庫統計資訊
        
        Returns:
            Dict: 統計資訊
        """
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # ETF 數量
        cursor.execute("SELECT COUNT(*) FROM etf_list WHERE etf_code LIKE '%A'")
        etf_count = cursor.fetchone()[0]
        
        # 持股記錄總數
        cursor.execute("SELECT COUNT(*) FROM holdings")
        holdings_count = cursor.fetchone()[0]
        
        # 日期範圍
        cursor.execute("SELECT MIN(date), MAX(date) FROM holdings")
        date_range = cursor.fetchone()
        
        # 最新更新的 ETF
        cursor.execute("""
            SELECT etf_code, MAX(date) as latest_date 
            FROM holdings 
            GROUP BY etf_code 
            ORDER BY latest_date DESC 
            LIMIT 5
        """)
        latest_updates = cursor.fetchall()
        
        conn.close()
        
        return {
            'total_etfs': etf_count,
            'total_holdings': holdings_count,
            'date_range': {
                'start': date_range[0],
                'end': date_range[1]
            },
            'latest_updates': [
                {'etf_code': row[0], 'date': row[1]} 
                for row in latest_updates
            ]
        }
