#!/usr/bin/env python3
"""MA20 回踩关注池扫描 —— 输出指定交易日收盘确认的 ma20_pullback 信号。

判据一律来自 tech_indicators.ma20_pullback（与回测、paper-sim 同一套代码），
本脚本不重复实现信号或离场规则。

股票池 = stocks 站点关注池（scripts/sync_watchlist.py 产出的
data/watchlist_site.csv），剔除 category 为 dividend / sunset 的票；
再套基础可交易条件：非 ST、上市满一年、未退市、剔除北交所。
买入口径：信号日收盘建仓（paper-sim）；离场由 tech_indicators 的
ma20_pullback_exit_reason_series 在后续交易日收盘判定。

用法：
    ./venv/bin/python scripts/scan_ma20_pullback.py
    ./venv/bin/python scripts/scan_ma20_pullback.py --date 20261217 --csv /tmp/ma20.csv
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tech_indicators.ma20_pullback import (  # noqa: E402
    MA20_PULLBACK_MA60_PERIOD,
    ma20_pullback_distance_series,
    ma20_pullback_moving_averages,
    ma20_pullback_signal_series,
)

from scripts.runtime_paths import data_path, stock_db_path  # noqa: E402

DB = stock_db_path()
BARS = 70  # 61 根即可确认 MA20/MA60 与双线斜率，留 9 根余量
DEFAULT_POOL = data_path("watchlist_site.csv")  # sync_watchlist.py 的产物
EXCLUDED_CATEGORIES = {"dividend", "sunset"}

CSV_COLUMNS = [
    "代码", "名称", "行业", "信号日", "收盘价", "当日涨幅%",
    "距60日高点%", "距MA20%", "MA20", "MA60", "阳线",
]


def latest_date(con: sqlite3.Connection) -> str:
    return con.execute("SELECT MAX(trade_date) FROM daily").fetchone()[0]


def load_pool(path: Path | None = None) -> tuple[list[str], int]:
    """读取 stocks 站点关注池，剔除 dividend / sunset 分类。

    返回 (保留的 ts_code 列表, 被剔除的分类数量)。与 19:45 信号任务的
    tracked=1 AND category NOT IN ('dividend','sunset') 同口径。
    """
    pool_path = path or DEFAULT_POOL
    if not pool_path.exists():
        sys.exit(f"关注池不存在：{pool_path}（先跑 scripts/sync_watchlist.py 从 stocks 站点同步，"
                 f"或用 --codes 指定个股）")
    frame = pd.read_csv(pool_path, dtype=str).fillna("")
    if "category" in frame.columns:
        keep = frame[~frame["category"].isin(EXCLUDED_CATEGORIES)]
        skipped = len(frame) - len(keep)
    else:
        keep = frame
        skipped = 0
    codes = [c.strip() for c in keep.get("code", pd.Series(dtype=str)).tolist() if c.strip()]
    if not codes:
        sys.exit(f"关注池为空：{pool_path}（剔除分红/夕阳分类后无标的）")
    return codes, skipped


def universe(con: sqlite3.Connection, min_list_date: str,
             pool_codes: list[str] | None = None) -> pd.DataFrame:
    """非 ST、已上市满一年、未退市、非北交所；pool_codes 非空时再限定在站点池内。"""
    frame = pd.read_sql_query(
        "SELECT ts_code, name, industry, list_date, delist_date FROM stock_basic "
        "WHERE name NOT LIKE '%ST%' AND list_date <= ?",
        con, params=(min_list_date,),
    )
    frame = frame[frame.delist_date.isna() | (frame.delist_date == "")]
    frame = frame[~frame.ts_code.str.endswith(".BJ")]
    if pool_codes is not None:
        frame = frame[frame.ts_code.isin(set(pool_codes))]
    return frame


def load_bars(con: sqlite3.Connection, code: str, day: str) -> pd.DataFrame | None:
    rows = pd.read_sql_query(
        "SELECT d.trade_date, d.open, d.high, d.low, d.close, d.pct_chg, a.adj_factor "
        "FROM daily d JOIN adj_factor a ON a.ts_code = d.ts_code AND a.trade_date = d.trade_date "
        "WHERE d.ts_code = ? AND d.trade_date <= ? ORDER BY d.trade_date DESC LIMIT ?",
        con, params=(code, day, BARS),
    )
    if rows.empty:
        return None
    rows = rows.iloc[::-1].reset_index(drop=True)
    if rows["adj_factor"].isna().any():
        return None
    k = rows["adj_factor"] / rows["adj_factor"].iloc[-1]  # 前复权：以样本末日为基准
    out = pd.DataFrame({"trade_date": rows.trade_date.astype(str).values})
    for col in ("open", "high", "low", "close"):
        out[col] = (rows[col] * k).astype("float64").values
    out["pct_chg"] = rows.pct_chg.values
    return out


def scan_one(df: pd.DataFrame, name: str, industry: str) -> dict | None:
    """返回最后一根（目标交易日）的命中明细，不命中返回 None。"""
    if len(df) <= MA20_PULLBACK_MA60_PERIOD:
        return None
    signal = ma20_pullback_signal_series(df)
    if not bool(signal.iloc[-1]):
        return None
    close = float(df["close"].iloc[-1])
    ma20, ma60 = ma20_pullback_moving_averages(df["close"])
    distance = float(ma20_pullback_distance_series(df).iloc[-1])
    dd60 = (close / float(df["high"].tail(60).max()) - 1.0) * 100
    return dict(
        signal_date=str(df["trade_date"].iloc[-1]),
        close=round(close, 2),
        pct_chg=round(float(df["pct_chg"].iloc[-1]), 2),
        dd60=round(dd60, 1),
        ma20_dist=round(distance * 100, 2),
        ma20=round(float(ma20.iloc[-1]), 2),
        ma60=round(float(ma60.iloc[-1]), 2),
        name=name,
        industry=industry,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="MA20 回踩 · stocks 站点关注池扫描")
    ap.add_argument("--date", help="扫描日，默认库里最新交易日")
    ap.add_argument("--csv", help="把结果导出成 CSV")
    ap.add_argument("--codes", help="只扫指定票（需在关注池内）：逗号分隔代码，或 @文件（每行一个 ts_code）")
    ap.add_argument("--limit", type=int, default=60, help="控制台最多列多少行")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    day = args.date or latest_date(con)
    if not day:
        sys.exit("行情库为空")
    pool_codes, skipped_cat = load_pool()
    uni = universe(con, str(int(day[:4]) - 1) + "0101", pool_codes)
    if args.codes:
        wanted = (open(args.codes[1:]).read().split() if args.codes.startswith("@")
                  else [c.strip() for c in args.codes.split(",") if c.strip()])
        uni = uni[uni.ts_code.isin(wanted)]
        print(f"限定票池 {len(wanted)} 只 → 池内满足基础条件的 {len(uni)} 只", file=sys.stderr)

    rows: list[dict] = []
    scanned = 0
    for code, name, industry in uni[["ts_code", "name", "industry"]].itertuples(index=False):
        bars = load_bars(con, code, day)
        if bars is None or len(bars) <= MA20_PULLBACK_MA60_PERIOD:
            continue
        if str(bars["trade_date"].iloc[-1]) != str(day):
            continue
        scanned += 1
        hit = scan_one(bars, str(name or ""), str(industry or ""))
        if hit:
            hit["ts_code"] = code
            rows.append(hit)
    con.close()

    frame = pd.DataFrame(rows, columns=[
        "ts_code", "name", "industry", "signal_date", "close", "pct_chg",
        "dd60", "ma20_dist", "ma20", "ma60",
    ])
    if rows:
        frame = frame.sort_values("ts_code").reset_index(drop=True)
        out = pd.DataFrame({
            "代码": frame["ts_code"], "名称": frame["name"], "行业": frame["industry"],
            "信号日": frame["signal_date"], "收盘价": frame["close"],
            "当日涨幅%": frame["pct_chg"], "距60日高点%": frame["dd60"],
            "距MA20%": frame["ma20_dist"], "MA20": frame["ma20"], "MA60": frame["ma60"],
            "阳线": "是",
        })
    else:
        out = pd.DataFrame(columns=CSV_COLUMNS)
    if args.csv:
        out.to_csv(args.csv, index=False, encoding="utf-8-sig")

    print(f"扫描日 {day}｜stocks 站点关注池 {len(pool_codes)} 只（另剔除分红/夕阳 {skipped_cat} 只，"
          f"池内满足非ST/上市满一年/非北交所条件 {len(uni)} 只）：{scanned} 只有效行情，"
          f"命中 MA20 回踩 {len(rows)} 笔")
    if rows:
        print(out.head(args.limit).to_string(index=False))
    else:
        print("无信号。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
