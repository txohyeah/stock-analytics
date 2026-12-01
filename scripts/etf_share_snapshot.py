#!/usr/bin/env python3
"""当日 ETF 份额快照；仅交易日调用，行情全部解析完成后串行写入。"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.sync.base import is_trade_day_today, today_yyyymmdd
from app.sync.registry import ETF_SENTINEL_CODES
from app.tushare_client import TushareClient


class _CalendarStore:
    driver = "sqlite"
    # 复用调用者连接，避免第二个 SQLite 写连接。
    def __init__(self, con):
        self.con = con

    def query(self, sql, params=()):
        return self.con.execute(sql, params).fetchall()


class _CalendarClient:
    def __init__(self, settings):
        self.settings = settings

    def query(self, *args, **kwargs):
        return TushareClient(self.settings).query(*args, **kwargs)


def _number(value):
    try:
        n = float(str(value).replace(',', ''))
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def _tushare_rows(con, date):
    """tushare fund_share 为主源：份额按实际披露日入库（可能为 T-1），单位万份→份。

    2026-12-01 改：akshare 全市场快照的「最新份额」实测滞后 3 个交易日
    （11-27 抓到的值与 tushare 11-24 完全一致），旧实现按抓取日入库会错标日期；
    且东财接口本机不可达。tushare 逐只查询准确且 15 只 15 次请求即可。
    """
    client = TushareClient(get_settings())
    start = (datetime.strptime(date, "%Y%m%d") - timedelta(days=10)).strftime("%Y%m%d")
    rows = []
    for code in ETF_SENTINEL_CODES:
        try:
            frame = client.query('fund_share', ts_code=code, start_date=start, end_date=date)
        except Exception:
            continue
        if frame is None or frame.empty:
            continue
        r = frame.sort_values('trade_date').iloc[-1]
        trade_date = str(r['trade_date'])
        fd_share = _number(r['fd_share'])
        if not trade_date or fd_share is None or fd_share <= 0:
            continue
        close = con.execute("SELECT close FROM fund_daily WHERE ts_code=? AND trade_date=?",
                            (code, trade_date)).fetchone()
        rows.append((code, trade_date, fd_share * 1e4, close[0] if close else None,
                     'tushare:fund_share'))
    return rows


def _akshare_rows(date):
    """兜底：全市场快照（无历史参数，按抓取日入库，份额字段可能滞后）。"""
    import akshare as ak

    frame = ak.fund_etf_spot_em()
    required = {'代码', '最新份额', '最新价'}
    if not required.issubset(frame.columns):
        raise ValueError('快照字段不完整')
    by_symbol = {c.split('.')[0]: c for c in ETF_SENTINEL_CODES}
    rows = []
    now = datetime.now().isoformat(timespec='seconds')
    for _, r in frame.iterrows():
        code = by_symbol.get(str(r['代码']).strip().zfill(6))
        shares = _number(r['最新份额'])
        if code and shares is not None and shares > 0:
            rows.append((code, date, shares, _number(r['最新价']), 'akshare:spot'))
    return rows


def snapshot_today(con, date=None) -> dict:
    """返回已采集 {ts_code: shares}；拒绝历史日期，防止当日快照写成历史。"""
    today = today_yyyymmdd()
    date = date or today
    if date != today:
        raise ValueError("份额快照只支持今天，不能回补历史日期")
    settings = get_settings()
    if is_trade_day_today(_CalendarStore(con), _CalendarClient(settings), settings) is not True:
        return {}

    # 外呼失败或格式错误时尚未建表/写行；异常信息不回显第三方响应。
    rows = []
    try:
        rows = _tushare_rows(con, date)
    except Exception:
        rows = []
    if not rows:
        try:
            rows = _akshare_rows(date)
        except Exception:
            raise RuntimeError('ETF 份额快照失败或无有效数据') from None
    if not rows:
        raise RuntimeError('ETF 份额快照失败或无有效数据')
    with con:
        con.execute('''CREATE TABLE IF NOT EXISTS etf_share_daily(
            ts_code TEXT, trade_date TEXT, shares REAL, close REAL, captured_at TEXT,
            PRIMARY KEY(ts_code,trade_date))''')
        con.executemany('''INSERT INTO etf_share_daily VALUES(?,?,?,?,?)
            ON CONFLICT(ts_code,trade_date) DO UPDATE SET
            shares=COALESCE(excluded.shares,etf_share_daily.shares),
            close=COALESCE(excluded.close,etf_share_daily.close),
            captured_at=excluded.captured_at''', rows)
    return {r[0]: r[2] for r in rows}


def main():
    try:
        with sqlite3.connect(get_settings().db_sqlite_path) as con:
            result = snapshot_today(con)
        print(json.dumps(dict(ok=True, success=len(result), failed=[c for c in ETF_SENTINEL_CODES if c not in result]), ensure_ascii=False))
        return 0
    except Exception:
        print(json.dumps(dict(ok=False, success=0, failed=list(ETF_SENTINEL_CODES), error='ETF 份额快照失败'), ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
