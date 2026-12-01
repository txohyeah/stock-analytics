#!/usr/bin/env python3
"""起爆点信号 · 市场状态一级闸门验证（全市场信号级，2026-11-20）。

问题：把 market_state_daily 的「方向/状态」从展示层升级成开仓闸门值不值？
     —— 弱市不开仓，能否剔掉负期望？

口径（与 scripts/backtest_ignition.py、tech_indicators.ignition 完全同源，本脚本零规则数字）：
  · 信号 = 定稿 v2（ignition_signal_series：裸 CROSS(RSI6,40) + 位置过滤 + 形态过滤）
  · 出场 = IgnitionPosition.step（上沿全清 + 滚动结构止损，与实盘同一实现），逐笔独立模拟
  · 票池 = 全市场非 ST、非北交所、2022-01-01 前已上市（含退市股，stock_basic 全量）
  · 成本 = 买 0.1% + 卖 0.1%+印花 0.05%
  · 数据边界：stock.db 现仅存 2022-01-04 起（2026-10-19 清理），故样本 2022-2026

用法：
    cd /home/application/stock-analytics
    ./venv/bin/python scripts/backtest_regime_gate.py --end 20261119 --out /tmp/regime_cohort.csv
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from backtest_duanxian_volume import volume_confirm_signals  # noqa: E402
from backtest_ignition import DB, load_stock  # noqa: E402
from tech_indicators.ignition import IgnitionPosition  # noqa: E402

FEE, STAMP = 0.001, 0.0005
MAX_HOLD = 60


def universe(con: sqlite3.Connection) -> list[str]:
    df = pd.read_sql_query(
        "SELECT ts_code, name, list_date FROM stock_basic WHERE name NOT LIKE '%ST%'", con)
    df = df[~df.ts_code.str.endswith(".BJ")]
    df = df[df.list_date.astype(str) <= "20210101"]
    return df.ts_code.tolist()


def sim_one(df: pd.DataFrame, i: int, n: int) -> dict | None:
    """在第 i 根收盘建仓，按库的 IgnitionPosition 逐根推进，返回 (ret_net, days, reason)。"""
    close = df["close"].values
    high = df["high"].values
    low = df["low"].values
    open_ = df["open"].values
    upper = df["upper"].values
    entry = float(close[i])
    if not np.isfinite(entry) or entry <= 0:
        return None
    pos = IgnitionPosition.open_at(entry, i, float(high[i]), low)
    for j in range(i + 1, min(i + 1 + MAX_HOLD, n)):
        act = pos.step(j, open_[j], high[j], low[j], close[j], upper[j], low)
        if act is None:
            continue
        kind, reason = act
        if kind == "full":
            exit_px = float(close[j]) if np.isfinite(close[j]) else float(pos.highest)
            ret = exit_px * (1 - FEE - STAMP) / (entry * (1 + FEE)) - 1
            return dict(ret=ret, days=j - i, reason=reason, exited=True)
    j = min(i + MAX_HOLD, n - 1)
    ret = float(close[j]) * (1 - FEE - STAMP) / (entry * (1 + FEE)) - 1
    return dict(ret=ret, days=j - i, reason="未出(60根截断)", exited=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="20220101")
    ap.add_argument("--end", default="20261119")
    ap.add_argument("--min-bars", type=int, default=120, help="信号最少预热根数")
    ap.add_argument("--out", default="/tmp/regime_cohort.csv")
    ap.add_argument("--limit", type=int, default=0, help="仅调试：只跑前 N 只")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    codes = universe(con)
    if args.limit:
        codes = codes[: args.limit]
    rows = []
    for k, code in enumerate(codes, 1):
        if k % 500 == 0:
            print(f"  … {k}/{len(codes)} 只，已收 {len(rows)} 笔信号", flush=True)
        df = load_stock(con, code, args.start, args.end)
        if df is None:
            continue
        n = len(df)
        variants = {
            "v2": [i for i in np.flatnonzero(df["sig_v2"].fillna(False).values)
                   if i >= args.min_bars and i < n - 5],
            "bare": [i for i in np.flatnonzero(df["sig_bare"].fillna(False).values)
                     if i >= args.min_bars and i < n - 5],
        }
        if not variants["v2"] and not variants["bare"]:
            continue
        vc = volume_confirm_signals(df)
        lian = vc["sig_liangtuo"].fillna(False).values
        obv = vc["sig_obv"].fillna(False).values if "sig_obv" in vc else np.zeros(n, bool)
        close = df["close"].values
        low60 = pd.Series(df["low"].values).rolling(60).min().values
        off_low = close / low60 - 1
        hi60 = pd.Series(df["high"].values).rolling(60).max().values
        dd60 = close / hi60 - 1
        for variant, idx in variants.items():
            for i in idx:
                r = sim_one(df, i, n)
                if r is None:
                    continue
                f20 = (close[i + 20] / close[i] - 1) if i + 20 < n and np.isfinite(close[i + 20]) else np.nan
                rows.append(dict(ts_code=code, variant=variant, signal_date=df["trade_date"].values[i],
                                 off_low=float(off_low[i]) if np.isfinite(off_low[i]) else np.nan,
                                 dd60=float(dd60[i]) if np.isfinite(dd60[i]) else np.nan,
                                 liangtuo=bool(lian[i]), obv=bool(obv[i]),
                                 f20=f20, **r))
    con.close()
    t = pd.DataFrame(rows)
    t.to_csv(args.out, index=False, encoding="utf-8-sig")
    print(f"\n共 {len(t)} 笔信号 → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
