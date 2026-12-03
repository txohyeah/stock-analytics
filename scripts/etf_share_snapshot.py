#!/usr/bin/env python3
"""ETF 上一交易日份额快照，解析腾讯响应后串行写入。

腾讯行情 qt.gtimg.cn 未提供独立的份额日期，按现场核对口径归入上一交易日。
"""
from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import sys

import requests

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


def _quote_symbol(code: str) -> str:
    prefix = "sh" if code.endswith(".SH") else "sz"
    return f"{prefix}{code.split('.')[0]}"


def _fetch_tencent_quotes(codes) -> dict:
    """返回 {ts_code: shares}；一次请求取回白名单全部代码。"""
    symbols = ",".join(_quote_symbol(code) for code in codes)
    response = requests.get(
        f"https://qt.gtimg.cn/q={symbols}",
        timeout=20,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.qq.com/",
        },
    )
    response.raise_for_status()
    text = response.content.decode("gbk", errors="replace")
    quotes = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("v_") or '="' not in line:
            continue
        body = line.split('="', 1)[1].rsplit('"', 1)[0]
        fields = body.split("~")
        # 现场样本的 72/73/76 均为总份额，按顺序取有效值。
        if len(fields) < 77 or not fields[2].strip():
            continue
        suffix = ".SH" if line.startswith("v_sh") else ".SZ"
        ts_code = f"{fields[2].strip()}{suffix}"
        if ts_code not in codes:
            continue
        for index in (72, 73, 76):
            shares = _number(fields[index])
            if shares is not None and shares > 0:
                quotes[ts_code] = shares
                break
    return quotes


def snapshot_today(con, date=None) -> dict | None:
    """按上一交易日归档腾讯 ETF 份额，非交易日返回 None。"""
    today = today_yyyymmdd()
    if date and date != today:
        raise ValueError("份额快照只支持今天运行，不能回补历史日期")
    calendar = con.execute(
        "SELECT MAX(is_open) FROM trade_cal WHERE cal_date=?", (today,)
    ).fetchone()[0]
    if calendar is None:
        settings = get_settings()
        calendar = is_trade_day_today(_CalendarStore(con), _CalendarClient(settings), settings)
        if calendar is None:
            raise RuntimeError("无法确定今日是否为交易日")
    if not calendar:
        return None
    share_date = con.execute(
        "SELECT MAX(cal_date) FROM trade_cal WHERE cal_date<? AND is_open=1", (today,)
    ).fetchone()[0]
    if not share_date:
        raise RuntimeError("交易日历缺少上一交易日")
    quotes = _fetch_tencent_quotes(ETF_SENTINEL_CODES)
    if not quotes:
        raise RuntimeError("腾讯 ETF 快照失败或无有效数据")
    prices = {}
    if con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fund_daily'"
    ).fetchone():
        prices = dict(con.execute(
            "SELECT ts_code, close FROM fund_daily WHERE trade_date=?", (share_date,)
        ))
    rows = []
    captured_at = f"tencent:qt:{datetime.now().isoformat(timespec='seconds')}"
    for code in ETF_SENTINEL_CODES:
        shares = quotes.get(code)
        if shares is None:
            continue
        close = _number(prices.get(code))
        if close is not None and close <= 0:
            close = None
        rows.append((code, share_date, shares, close, captured_at))
    with con:
        con.execute('''CREATE TABLE IF NOT EXISTS etf_share_daily(
            ts_code TEXT, trade_date TEXT, shares REAL, close REAL, captured_at TEXT,
            PRIMARY KEY(ts_code,trade_date))''')
        con.executemany('''INSERT INTO etf_share_daily VALUES(?,?,?,?,?)
            ON CONFLICT(ts_code,trade_date) DO UPDATE SET
            shares=COALESCE(excluded.shares,etf_share_daily.shares),
            close=excluded.close,
            captured_at=excluded.captured_at''', rows)
    return {r[0]: r[2] for r in rows}


def main():
    try:
        with sqlite3.connect(get_settings().db_sqlite_path) as con:
            result = snapshot_today(con)
        if result is None:
            print(json.dumps(dict(ok=True, skipped=True, success=0, failed=[]), ensure_ascii=False))
            return 0
        failed = [c for c in ETF_SENTINEL_CODES if c not in result]
        if failed:
            # 防 2026-12-03 类事故：部分代码无份额时不能报 success 吞掉缺口。
            print(json.dumps(dict(ok=False, success=len(result), failed=failed, error='部分代码无份额'), ensure_ascii=False))
            return 2
        print(json.dumps(dict(ok=True, success=len(result), failed=[]), ensure_ascii=False))
        return 0
    except Exception:
        print(json.dumps(dict(ok=False, success=0, failed=list(ETF_SENTINEL_CODES), error='ETF 份额快照失败'), ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
