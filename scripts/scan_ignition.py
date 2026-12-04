#!/usr/bin/env python3
"""起爆点每日扫描 —— 全市场跑一遍，给出买点候选、优先级与可直接下单的止损位。

判据一律来自 tech_indicators.ignition（与回测、实盘计划同一套代码），本脚本不重复实现任何一条。

优先级怎么排（不用假精确的综合分，只按数据支持的规则）：
  1) 位置档位：A = 距60日高点<-40% 且 距60日低点>5%（历史单票胜率 73% 那一档）
               B = 只满足其中一条；C = 都不满足
     —— 位置条件在这里是**排序权重**，不是一票否决（回测已证明当否决用会让 71% 的票几年等不到一次信号）
  2) 同档内三级排序：
     ① 量能确认（量托/OBV金叉，4日窗口）在前 —— 2026-09-18 定稿，8990 笔分层验证：
        有确认 f20 +8.9%/胜率65.8%，无 +4.2%/58.1%（独立回测同向）
     ② 离底分档（2026-10-08 定稿，29,810 笔三维交叉表，见 tech_indicators.ignition.off_low_band）：
        ②10~20% ≈ ③20~35%（已确认启动） > ④>35%（沉底警示）
        —— 离底在每个跌深档内部单调递增（控住跌深仍有 +3.68/+7.43/+8.68pp 独立增量），
        但 >35% 档 8 年里只有 2 年为正、池化被 2024 一年拉正，故不再「越高越靠前」。
        ⚠️ 该梯队优势只在大盘 MA60 下方成立 → ②③④ 档位仍只用于排序与标注。
        2026-10-09 用户拍板升级：①5~10% 刚触底档整体剔除出超跌起爆档（单列「刚触底」
        观察档，不建仓、推送不列明细）——剔除后合并 n=15,183：f20 +6.96%/胜率 64.9%。
     ③ 档内仍按「离底高度」（距60日低点%）降序
     原「60日日均振幅降序」被否决：与 f20 基本无关（秩相关 -0.02），最高振幅档胜率最低、先止损率 39%，
     三段时段检验中高振幅组始终垫底（详见 memory/2026-09-18 振幅分层验证）。

用法：
    cd /home/application/stock-analytics
    ./venv/bin/python scripts/scan_ignition.py                 # 扫最新交易日
    ./venv/bin/python scripts/scan_ignition.py --days 3        # 最近3个交易日内的信号都列出来
    ./venv/bin/python scripts/scan_ignition.py --date 20260904 --csv /tmp/scan.csv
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
sys.path.insert(0, str(ROOT / 'scripts'))

from tech_indicators.ignition import (  # noqa: E402
    ignition_stop_line,
    IGNITION_DEEP_DRAWDOWN_PCT,
    IGNITION_STOP_BARS,
    IGNITION_STOP_PCT,
    IGNITION_OFF_BOTTOM_PCT,
    IGNITION_OFF_BOTTOM_MIN_PCT,
    IGNITION_RSI_PERIOD,
    OFF_LOW_BAND_LABELS,
    off_low_band,
    golden_channel_state,
    ignition_candle_filter,
    ignition_cross_signal,
    ignition_position_filter,
    ignition_rsi,
)
from backtest_duanxian_volume import volume_confirm_signals  # noqa: E402

from scripts.runtime_paths import stock_db_path  # noqa: E402

DB = stock_db_path()
BARS = 140          # 预热长度：60日位置窗口 + RSI/通道都要留够
ADJ = "adj_factor"
VOL_CONFIRM_WINDOW = 4   # 量能确认窗口：[t-3, t] 共 4 天，与回测 confirm 模式一致


def latest_date(con) -> str:
    return con.execute("SELECT MAX(trade_date) FROM daily").fetchone()[0]


def universe(con, min_list_days: int) -> pd.DataFrame:
    """非 ST、已上市满一年、有近期行情的票。"""
    frame = pd.read_sql_query(
        "SELECT ts_code, name, industry, list_date, delist_date FROM stock_basic "
        "WHERE name NOT LIKE '%ST%' AND list_date <= ?",
        con, params=(min_list_days,),
    )
    frame = frame[frame.delist_date.isna() | (frame.delist_date == "")]
    frame = frame[~frame.ts_code.str.endswith(".BJ")]   # 2026-09-18 用户定：北交所不扫（30%涨跌停、流动性结构不同，结论不可迁移）
    return frame


def load_bars(con, code: str) -> pd.DataFrame | None:
    rows = pd.read_sql_query(
        f"SELECT d.trade_date, d.open, d.high, d.low, d.close, d.pct_chg, d.vol, a.{ADJ} "
        f"FROM daily d JOIN {ADJ} a ON a.ts_code = d.ts_code AND a.trade_date = d.trade_date "
        "WHERE d.ts_code = ? ORDER BY d.trade_date DESC LIMIT ?",
        con, params=(code, BARS),
    )
    if rows.empty:
        return None
    rows = rows.iloc[::-1].reset_index(drop=True)
    if rows[f"{ADJ}"].isna().any():
        return None
    k = rows[ADJ] / rows[ADJ].iloc[-1]                  # 前复权：一律以样本末日为基准
    out = pd.DataFrame({"trade_date": rows.trade_date.values})
    for col in ("open", "high", "low", "close"):
        out[col] = (rows[col] * k).astype("float64").values
    out["vol"] = rows.vol.values
    out["pct_chg"] = rows.pct_chg.values
    return out


def scan_one(df: pd.DataFrame, name: str, industry: str) -> list[dict]:
    """返回该票最近若干根的判定明细（每根一条，调用方按日期筛）。"""
    cross = ignition_cross_signal(df).values
    pos = ignition_position_filter(df).fillna(False).values
    candle = ignition_candle_filter(df).fillna(False).values
    rsi = ignition_rsi(df).values
    closes = df.close.values
    dd60 = (closes / pd.Series(df.high.values).rolling(60).max().values - 1) * 100
    low60 = (closes / pd.Series(df.low.values).rolling(60).min().values - 1) * 100
    amp = ((df.high.values - df.low.values) / np.where(closes == 0, np.nan, closes) * 100)[-60:]
    volx = df.vol.values / np.where(pd.Series(df.vol.values).shift(1).values == 0, np.nan,
                                    pd.Series(df.vol.values).shift(1).values)
    channel = golden_channel_state(df, causal=True)
    upper = channel["upper"].values
    bear = channel["bear"].values
    prev_rsi = np.concatenate([[np.nan], rsi[:-1]])
    # 量能确认（辅助，不参与信号判定）：量托 / OBV金叉，3 个交易日内（含当天）触发过即确认
    vc = volume_confirm_signals(df)
    liangtuo_win = vc["sig_liangtuo"].fillna(False).rolling(VOL_CONFIRM_WINDOW, min_periods=1).max().fillna(0).astype(bool).values
    obv_win = vc["sig_obv"].fillna(False).rolling(VOL_CONFIRM_WINDOW, min_periods=1).max().fillna(0).astype(bool).values
    out = []
    for i in range(len(df)):
        if np.isnan(dd60[i]) or np.isnan(rsi[i]) or np.isnan(np.nanmean(amp)):
            continue                       # 预热不足 60 根的开头几根跳过（不是整只票作废）
        # 与回测/实盘同一套止损定义（库 ignition_stop_line，唯一实现）：
        # 明日检查用的滚动线 = max(买价×(1-10%), 截至今日的最近30根最低价)——窗口含今日（建仓根）、不含明日（检查根）
        stop = ignition_stop_line(float(closes[i]), df.low.values, i + 1)
        liangtuo_ok = bool(liangtuo_win[i])
        obv_ok = bool(obv_win[i])
        out.append(dict(
            trade_date=str(df.trade_date.iloc[i]), close=round(float(closes[i]), 2),
            stop=round(stop, 2), stop_pct=round((stop / float(closes[i]) - 1) * 100, 1),
            pct_chg=round(float(df.pct_chg.values[i]), 2), rsi=round(float(rsi[i]), 1),
            cross=bool(cross[i]),
            first_cross=bool(cross[i]) and (np.isnan(prev_rsi[i]) or prev_rsi[i] < 40),
            position_ok=bool(pos[i]), candle_ok=bool(candle[i]),
            dd60=round(float(dd60[i]), 1), off_low=round(float(low60[i]), 1),
            amp60=round(float(np.nanmean(amp)), 2),
            vol_x=round(float(volx[i]), 2) if not np.isnan(volx[i]) else None,
            to_upper=round((float(upper[i]) / float(closes[i]) - 1) * 100, 1) if np.isfinite(upper[i]) else None,
            bear=bool(bear[i]), name=name, industry=industry, ts_code=None,
            liangtuo_ok=liangtuo_ok, obv_ok=obv_ok,
            vol_confirm=liangtuo_ok or obv_ok,
        ))
    return out


def tier(hit: dict, deep_pct: float, slope: float) -> tuple[int, str]:
    """五道条件合成五档。名字即含义，不做一票否决式的隐藏过滤。

    超跌起爆：60日内至少跌过 deep_pct%，且已离底 ≥10%（2026-10-09 拍板，原 5% 起），
              且弹回不超过跌幅的 slope 倍 —— 剔除①档后合并 n=15,183：f20 +6.96%/胜率 64.9%
    刚触底  ：跌幅够、已离底 ≥5% 但 <10%、未追高 —— 历史全表最弱档
              （f20 +2.15%/胜率 53.5%/止损 31.1%，14,635 笔），2026-10-09 拍板不建仓，仅观察
    未离底  ：跌幅够但还贴着 60 日低点（下跌中继风险，历史 f20 最差）
    追高    ：已弹回超过跌幅的 slope 倍（掉100弹回80，不是抄底）
    浅回调  ：60日内根本没跌到 deep_pct%（强势票的小回调，历史 f20 期望≈0）
    """
    dd, off = hit["dd60"], hit["off_low"]
    deep = dd <= -deep_pct
    off_bottom = off >= IGNITION_OFF_BOTTOM_PCT
    confirmed = off >= IGNITION_OFF_BOTTOM_MIN_PCT
    chased = off > slope * abs(dd)
    if deep and confirmed and not chased:
        return 0, "超跌起爆"
    if deep and chased:
        return 4, "追高"
    if deep and off_bottom:
        return 1, "刚触底"
    if not off_bottom:
        return 3, "未离底"
    return 2, "浅回调"


ORDER = {"超跌起爆": 0, "刚触底": 1, "浅回调": 2, "未离底": 3, "追高": 4}


def main() -> int:
    ap = argparse.ArgumentParser(description="起爆点全市场扫描")
    ap.add_argument("--date", help="扫描日，默认库里最新交易日")
    ap.add_argument("--days", type=int, default=1, help="回看几个交易日内的上穿（默认 1 = 只看当日）")
    ap.add_argument("--csv", help="把结果导出成 CSV")
    ap.add_argument("--limit", type=int, default=60, help="最多列多少行")
    ap.add_argument("--all", action="store_true", help="包含 C 档（深跌未到位且未离底）")
    ap.add_argument("--codes", help="只扫指定票池：逗号分隔代码，或 @文件（每行一个 ts_code）")
    ap.add_argument("--deep", type=float, default=30, help="超跌门槛：60日内至少跌过百分之几（默认 30）")
    ap.add_argument("--slope", type=float, default=0.75,
                    help="追高上限：弹回幅度不超过跌幅的这个倍数（默认 0.75；设 99 等于不启用）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    day = args.date or latest_date(con)
    uni = universe(con, str(int(day[:4]) - 1) + "0101" if day[4:] >= "0101" else day)
    if args.codes:
        wanted = (open(args.codes[1:]).read().split() if args.codes.startswith("@")
                  else [c.strip() for c in args.codes.split(",") if c.strip()])
        uni = uni[uni.ts_code.isin(wanted)]
        print(f"限定票池 {len(wanted)} 只 → 池内满足基础条件（非ST、上市满一年、未退市）的 {len(uni)} 只", file=sys.stderr)
    basic = pd.read_sql_query(
        "SELECT ts_code, name, industry FROM stock_basic WHERE name NOT LIKE '%ST%'", con
    ).set_index("ts_code")

    rows: list[dict] = []
    done = 0
    for code in uni.ts_code:
        bars = load_bars(con, code)
        done += 1
        if done % 800 == 0:
            print(f"  … 已扫 {done}/{len(uni)}", file=sys.stderr)
        if bars is None or len(bars) < 90:
            continue
        name = basic.at[code, "name"] if code in basic.index else ""
        industry = basic.at[code, "industry"] if code in basic.index else ""
        detail = scan_one(bars, name, industry)
        window = {h["trade_date"]: h for h in detail}
        dates = [d for d in window if d <= day][-args.days:]
        for d in dates:
            hit = window[d]
            if not hit["cross"]:
                continue
            hit["ts_code"] = code
            hit["signal_date"] = d
            rows.append(hit)
    con.close()

    if not rows:
        if args.csv:
            pd.DataFrame(columns=["trade_date", "收盘价", "止损价", "距止损%", "当日涨幅%", f"RSI{IGNITION_RSI_PERIOD}", "当日上穿", "首次上穿", "位置达标", "形态干净", "距60日高点%", "距60日低点%", "60日日均振幅%", "量/昨量", "距金牛上沿%", "熊市通道中", "名称", "行业", "代码", "量托确认", "OBV金叉确认", "量能确认", "信号日", "位置档位", "tier_n", "band_rank", "离底档位"]).to_csv(args.csv, index=False, encoding="utf-8-sig")
        print("无信号。")
        return 0
    hits = pd.DataFrame(rows).drop_duplicates("ts_code")
    hit_tiers = hits.apply(lambda r: tier(r, args.deep, args.slope), axis=1)
    hits["tier"], hits["tier_n"] = hit_tiers.str[1], hit_tiers.map(lambda x: ORDER[x[1]])
    hits["band_rank"], hits["off_band"] = zip(*hits.off_low.map(off_low_band))
    hits = hits.sort_values(["tier_n", "vol_confirm", "band_rank", "off_low"],
                            ascending=[True, False, True, False])
    shown = hits if args.all else hits[hits.tier == "超跌起爆"]
    if args.csv:
        hits.rename(columns=dict(
            ts_code="代码", name="名称", industry="行业", tier="位置档位", signal_date="信号日",
            close="收盘价", pct_chg="当日涨幅%", rsi=f"RSI{IGNITION_RSI_PERIOD}",
            position_ok="位置达标", candle_ok="形态干净", dd60="距60日高点%",
            off_low="距60日低点%", off_band="离底档位", amp60="60日日均振幅%", vol_x="量/昨量",
            to_upper="距金牛上沿%", bear="熊市通道中", stop="止损价", stop_pct="距止损%",
            cross="当日上穿", first_cross="首次上穿",
            liangtuo_ok="量托确认", obv_ok="OBV金叉确认", vol_confirm="量能确认")).to_csv(args.csv, index=False, encoding="utf-8-sig")
        print(f"\n已导出全部 {len(hits)} 行 → {args.csv}")

    print(f"\n扫描日 {day}（回看 {args.days} 个交易日）｜全市场非ST已上市满一年（剔北交所）：{len(uni)} 只，"
          f"有行情且指标可用：{done} 只扫完")
    dist = "、".join(f"{k} {(hits.tier==k).sum()}" for k in ORDER)
    print(f"命中起爆点上穿 {len(hits)} 只 → {dist}")
    ig = hits[hits.tier == "超跌起爆"]
    if len(ig):
        band_dist = "、".join(f"{lab} {int((ig.off_band == lab).sum())}"
                              for lab in OFF_LOW_BAND_LABELS if int((ig.off_band == lab).sum()) > 0)
        print(f"超跌起爆离底分档：{band_dist}")
    print(f"（超跌起爆 = 60日内跌过{args.deep:.0f}% + 已离底≥{IGNITION_OFF_BOTTOM_MIN_PCT:.0f}% + "
          f"弹回不超跌幅×{args.slope}，历史 20 日期望 +7.0%、胜率 65%（2026-10-09 剔①档口径，n=15,183；"
          f"剔除前全档 +4.6%/59%）；"
          f"档内排序 2026-10-08 定稿：量能确认优先 → 离底分档（②10~20% ≈ ③20~35% 已确认启动 > "
          f"④>35% 沉底警示，档内再按离底高度降序），振幅仅展示不作排序键；"
          f"2026-10-09 拍板：①5~10% 刚触底档单列观察、不建仓不推送（历史全表最弱 +2.15%/53.5%）；"
          f"分档优势只在大盘 MA60 下方成立。"
          f"注：MA20/MA60 同向向下的趋势闸门经 24379 笔前向收益复验为反向过滤，不设）\n")
    cols = shown.head(args.limit).rename(columns=dict(
        ts_code="代码", name="名称", industry="行业", tier="档", close="收盘价", dd60="距60高%",
        off_low="距60低%", off_band="离底档", amp60="振幅%", vol_x="量/昨", to_upper="距上沿%", rsi="RSI6",
        stop="止损价", stop_pct="距止损%", pct_chg="涨幅%", signal_date="信号日",
        position_ok="位置", candle_ok="形态", bear="熊道",
        liangtuo_ok="量托", obv_ok="OBV", vol_confirm="量能确认"))
    cols = cols[["代码", "名称", "行业", "档", "收盘价", "止损价", "距止损%", "涨幅%", "RSI6",
                 "距60高%", "距60低%", "离底档", "振幅%", "量/昨", "距上沿%", "形态", "熊道",
                 "量托", "OBV", "量能确认"]]
    pd.set_option("display.unicode.east_asian_width", True)
    with pd.option_context("display.max_columns", None, "display.width", 220):
        print(cols.to_string(index=False))
    print("\n口径（2026-10-12 修订）：买入价=信号日收盘（一律当日建仓，已废除「>5% 次日买」）；"
          "「止损价」= max(买价×0.90, 最近30根最低价) 收盘触发、逐日滚动；"
          "盘中摸到金牛上沿但收盘收回下方（阴线或长上影）→ 全清（2026-09-05 实测优于减半）；"
          "移动止盈默认关闭（组合层实测关闭更优）；熊道仅作参考，不再触发清仓。「距上沿%」是到清仓价的空间。"
          "\n量能确认（辅助，不参与信号判定）：量托/OBV金叉在信号日及前 3 个交易日内触发过即打勾；"
          "OBV金叉口径=OBV 上穿其 100 日均线（MA100，我方实现自选，非通达信默认 MA30）；"
          "回测口径：超跌起爆+量能确认 278→162 笔(-42%)、f20 +8.01%→+10.03%，仅作仓位参考，不构成过滤。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
