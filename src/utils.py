"""
工具函數模組
"""
from datetime import datetime, timedelta
from typing import List
from loguru import logger

from src.trading_calendar import is_trading_day


def is_active_etf(code: str) -> bool:
    """
    判斷股票代碼是否為主動式ETF（代碼A結尾）
    
    Args:
        code: 股票代碼
        
    Returns:
        bool: 是否為主動式ETF
    """
    return code.strip().upper().endswith('A')


def format_date(date_obj: datetime, format_string: str = '%Y-%m-%d') -> str:
    """
    格式化日期
    
    Args:
        date_obj: 日期物件
        format_string: 格式字串
        
    Returns:
        str: 格式化後的日期字串
    """
    return date_obj.strftime(format_string)


def get_trading_days(start_date: datetime, end_date: datetime) -> List[datetime]:
    """
    計算交易日（排除週末與證交所休市日，休市日清單見 src/trading_calendar.py）
    
    Args:
        start_date: 開始日期
        end_date: 結束日期
        
    Returns:
        List[datetime]: 交易日列表
    """
    trading_days = []
    current_date = start_date
    
    while current_date <= end_date:
        if is_trading_day(current_date):
            trading_days.append(current_date)
        current_date += timedelta(days=1)
    
    return trading_days


def setup_logging(log_path: str, log_level: str = "INFO"):
    """
    設定日誌記錄
    
    Args:
        log_path: 日誌檔案路徑
        log_level: 日誌級別
    """
    from loguru import logger
    import sys
    
    # 移除預設的 handler
    logger.remove()
    
    # 加入 console handler（彩色輸出）
    logger.add(
        sys.stderr,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>",
        level=log_level
    )
    
    # 加入 file handler
    logger.add(
        log_path,
        rotation="10 MB",  # 檔案達到 10 MB 時輪換
        retention="30 days",  # 保留 30 天
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function} - {message}",
        level=log_level
    )
    
    return logger

def get_user_agent() -> str:
    """獲取隨機 User-Agent"""
    import random
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Edge/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0"
    ]
    return random.choice(user_agents)
