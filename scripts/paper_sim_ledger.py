#!/usr/bin/env python3
"""模拟盘月度记账（只记账，不做排序键判定）。

背景：2026-11-20 用户定调「不再关注排序键，先观察一段时间」。原 paper_sim_rank_check.py
（量能确认三分 × 离底高度二分判定排序键）保留但不再作判据；本脚本只输出全池整体口径的
连续记录，用于日后回看「这半年到底有没有正期望」。

口径：
  - 已平仓：交易表全部平仓记录（含 .BJ，全池不剔除——无差别建仓才是真实结果），
    按信号所属自然月分组，给出笔数/胜率/笔均 ret/中位 ret/平均持仓天数
  - 在途：按最新行情快照的浮盈均值（仅方向参考，不当结果）
  - 比 ret 不比 pnl：金额受建仓额度分档影响

用法：cd /home/application/stock-analytics && ./venv/bin/python scripts/paper_sim_ledger.py
"""
import sqlite3
import sys
from pathlib import Path
from datetime import date

import pandas as pd

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.runtime_paths import data_path, stock_db_path  # noqa: E402
TODAY = date.today().strftime("%Y%m%d")


def main() -> None:
    con = sqlite3.connect(data_path("paper_sim.db"))
    tr = pd.read_sql_query(
        "SELECT t.ts_code, t.ret, t.days, t.reason, t.strategy, s.signal_date "
        "FROM trades t JOIN signal_pool s ON s.id=t.signal_id", con)
    op = pd.read_sql_query(
        "SELECT ts_code, entry_price_adj FROM signal_pool "
        "WHERE status='opened' AND strategy='ignition'", con)
    con.close()

    tr["month"] = tr.signal_date.str[:6]
    print(f"===== 模拟盘全池记账（{date.today():%Y-%m-%d}）已平仓 {len(tr)} 笔 =====")
    print(f"{'信号月':<8}{'笔数':>5}{'胜率':>8}{'笔均ret':>10}{'中位ret':>10}{'均持仓天':>10}")
    for m, g in tr.groupby("month"):
        print(f"{m:<8}{len(g):>5}{(g.ret > 0).mean() * 100:>7.1f}%"
              f"{g.ret.mean() * 100:>+9.2f}%{g.ret.median() * 100:>+9.2f}%{g.days.mean():>10.1f}")
    print(f"{'合计':<8}{len(tr):>5}{(tr.ret > 0).mean() * 100:>7.1f}%"
          f"{tr.ret.mean() * 100:>+9.2f}%{tr.ret.median() * 100:>+9.2f}%{tr.days.mean():>10.1f}")
    print("出场原因：" + tr.reason.value_counts().to_string().replace("\n", "、"))

    scon = sqlite3.connect(stock_db_path())
    px = pd.read_sql_query(
        f"SELECT d.ts_code, d.close*a.adj_factor AS px_adj FROM daily d "
        f"JOIN adj_factor a ON a.ts_code=d.ts_code AND a.trade_date=d.trade_date "
        f"WHERE d.trade_date=(SELECT MAX(trade_date) FROM daily WHERE trade_date<='{TODAY}')", scon)
    scon.close()
    op = op.merge(px, on="ts_code", how="inner")
    if len(op):
        op["unreal"] = op.px_adj / op.entry_price_adj - 1
        print(f"在途 {len(op)} 笔｜浮盈均值 {op.unreal.mean() * 100:+.2f}%｜"
              f"中位 {op.unreal.median() * 100:+.2f}%｜浮盈>0 {(op.unreal > 0).mean() * 100:.1f}%"
              "（未完整周期，仅方向）")


if __name__ == "__main__":
    main()
