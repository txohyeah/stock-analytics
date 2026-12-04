#!/usr/bin/env python3
"""regime_cohort 分析：市场状态一级闸门的分层与情景对比（2026-11-20）。

读 scripts/backtest_regime_gate.py 产出的逐笔样本，回答三件事：
  一、起爆信号的期望值到底由谁决定 —— 市场状态 vs 排序键（离底高度/量能确认）
  二、各闸门情景的逐笔期望（资金中性口径，主参考）
  三、方向是否跨年稳定（不是单年运气）

用法：./venv/bin/python scripts/analyze_regime_gate.py data/regime_cohort_2022_2026.csv
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.runtime_paths import data_path, stock_db_path  # noqa: E402

DB = stock_db_path()


def block(g: pd.DataFrame, label: str) -> None:
    if len(g) == 0:
        print(f"  {label:<20} n=0")
        return
    pf = g.ret > 0
    print(f"  {label:<20} n={len(g):5d}｜胜率 {pf.mean()*100:5.1f}%｜均ret {g.ret.mean()*100:+6.2f}%"
          f"｜中位 {g.ret.median()*100:+6.2f}%｜均盈 {g.ret[pf].mean()*100:+5.2f}%"
          f"｜均亏 {g.ret[~pf].mean()*100:+6.2f}%｜均持 {g.days.mean():4.1f}天")


def main() -> int:
    path = sys.argv[1] if len(sys.argv) > 1 else str(data_path("regime_cohort_2022_2026.csv"))
    t = pd.read_csv(path, dtype={"ts_code": str, "signal_date": str})
    t = t[t.exited].copy()             # 只保留正常出场；60 根截断的不参与
    con = __import__("sqlite3").connect(DB)
    ms = pd.read_sql_query("SELECT trade_date,mkt_dir,mkt_state,up_ratio,breadth20 FROM market_state_daily", con)
    con.close()
    t = t.merge(ms, left_on="signal_date", right_on="trade_date", how="left")
    t["year"] = t.signal_date.str[:4]

    for var, label in (("v2", "定稿 v2（位置+形态，与 8990 笔回测同源）"), ("bare", "裸 CROSS(RSI6,40)（更接近实盘无差别建仓）")):
        d = t[t.variant == var]
        if d.empty:
            continue
        print(f"\n{'='*100}\n【{label}】样本 {len(d)} 笔，{d.signal_date.min()}~{d.signal_date.max()}\n{'='*100}")

        print("\n一、基线（不加闸门）")
        block(d, "全样本")

        print("\n二、按市场方向 mkt_dir")
        for k, g in d.groupby(d.mkt_dir.fillna("NA")):
            block(g, str(k))

        print("\n三、按市场状态 mkt_state（方向×宽度）")
        for k, g in d.groupby(d.mkt_state.fillna("NA")):
            block(g, str(k))

        print("\n四、闸门情景（逐笔期望，资金中性）")
        up = d.up_ratio.fillna(1)
        scen = {
            "无闸门(基线)": d,
            "G1 仅above": d[d.mkt_dir == "above"],
            "G2 仅above_窄": d[d.mkt_state == "above_窄"],
            "G3 剔below_窄": d[d.mkt_state != "below_窄"],
            "G4 仅below(反向)": d[d.mkt_dir == "below"],
            "G5 仅恐慌日(up<30%)": d[up < 0.30],
        }
        base = d.ret.mean()
        for k, g in scen.items():
            block(g, k)
            if len(g):
                print(f"  {'':<20}   覆盖 {len(g)/len(d)*100:4.1f}% 的信号｜相对基线 {g.ret.mean()*100-base*100:+.2f}pp")

        print("\n五、跨年稳定性（胜率% / 均ret%）")
        yrs = sorted(d.year.unique())
        print(f"  {'':<10}" + "".join(f"{y:>22}" for y in yrs))
        for k in ["above", "below"]:
            cells = []
            for y in yrs:
                g = d[(d.year == y) & (d.mkt_dir == k)]
                cells.append(f"{(g.ret>0).mean()*100:5.1f}/n={len(g):4d}/{g.ret.mean()*100:+6.2f}" if len(g) else "        —          ")
            print(f"  {k:<10}" + "".join(f"{c:>22}" for c in cells))

        print("\n六、双层：市场方向 × 离底高度（本样本中位二分）")
        med = d.off_low.median()
        d2 = d.assign(off=d.off_low)
        for k, g in d2.groupby(d2.mkt_dir.fillna("NA")):
            block(g[g.off >= med], f"{k} 离底高(≥{med*100:.1f}%)")
            block(g[g.off < med], f"{k} 离底低(<{med*100:.1f}%)")

        print("\n七、双层：市场方向 × 量能确认")
        d3 = d.assign(vc=np.where(d.liangtuo, "量托", np.where(d.obv, "仅OBV", "无")))
        for k, g in d3.groupby(d3.mkt_dir.fillna("NA")):
            for v in ("量托", "仅OBV", "无"):
                block(g[g.vc == v], f"{k} {v}")

        print("\n八、日级等权（把每个建仓日当成一个样本，防少数聚类日主导）")
        for k, g in [("全样本", d)] + list(d.groupby(d.mkt_dir.fillna("NA"))):
            daily = g.groupby("signal_date").ret.mean()
            print(f"  {str(k):<12} 建仓日 {len(daily):4d} 天｜日均ret {daily.mean()*100:+6.2f}%｜"
                  f"日中位 {daily.median()*100:+6.2f}%｜赚钱日占比 {(daily>0).mean()*100:5.1f}%｜"
                  f"笔/日 中位 {g.groupby('signal_date').size().median():.0f}")

        print("\n九、聚类诊断：前 10 大建仓日占全部笔数比例 & 日间离散度")
        cnt = d.groupby("signal_date").size().sort_values(ascending=False)
        print(f"  前5日 {cnt.head(5).sum()/len(d)*100:5.1f}%｜前10日 {cnt.head(10).sum()/len(d)*100:5.1f}%"
              f"｜建仓日总数 {len(cnt)}｜单日最多 {cnt.iloc[0]} 笔")
        dr = d.groupby("signal_date").ret.mean()
        print(f"  日级 ret 标准差 {dr.std()*100:.2f}pp｜笔级 ret 标准差 {d.ret.std()*100:.2f}pp"
              f"｜有效样本量≈ 笔数/(1+平均聚类规模-1 的膨胀)= 笔级方差/日级方差 ≈ {(d.ret.std()/dr.std())**2:.0f} 个独立日")

        print("\n十、方向差异的日级 bootstrap（重采样建仓日，2000 次）")
        a = d[d.mkt_dir == "above"]; b = d[d.mkt_dir == "below"]
        if len(a) and len(b):
            rng = np.random.default_rng(7)
            da = a.groupby("signal_date").ret.mean(); db = b.groupby("signal_date").ret.mean()
            diffs = []
            for _ in range(2000):
                sa = da.sample(len(da), replace=True, random_state=int(rng.integers(1e9))).mean()
                sb = db.sample(len(db), replace=True, random_state=int(rng.integers(1e9))).mean()
                diffs.append(sb - sa)
            lo, hi = np.percentile(diffs, [2.5, 97.5])
            print(f"  below−above = {(db.mean()-da.mean())*100:+.2f}pp  95%CI [{lo*100:+.2f}, {hi*100:+.2f}]"
                  f"  {'（CI 不含 0，显著）' if lo>0 or hi<0 else '（CI 含 0，不显著）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
