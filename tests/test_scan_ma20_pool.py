#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 scan_ma20_pullback 的票池口径：只扫 stocks 站点关注池，剔除 dividend/sunset。

防的是 2026-12-18 口径漂移：paper-sim 的 MA20 回踩原本按全市场（非 ST/上市满一年/
剔北交所）扫描，与 19:45 站点池信号任务（tracked=1 且排除 dividend/sunset）不一致；
用户要求统一切到 stocks 站点池。测试只用临时文件，不碰生产数据。
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import scan_ma20_pullback as smp  # noqa: E402

failures = []


def check(name, cond, extra=""):
    print("  %s %s%s" % ("PASS" if cond else "FAIL", name, (" | " + extra) if extra else ""))
    if not cond:
        failures.append(name)


CSV = """code,name,category,subtype,added_at,synced_at
000063.SZ,中兴通讯,core,,2026-08-15T15:00:00,2026-12-17 20:24
300308.SZ,中际旭创,core,,2026-08-15T15:00:00,2026-12-17 20:24
688627.SH,精智达,swing,,2026-12-17T22:00:00,2026-12-17 20:24
300193.SZ,佳士科技,dividend,,2026-08-16T07:50:00,2026-12-17 20:24
600519.SH,贵州茅台,sunset,,2026-08-23T14:20:00,2026-12-17 20:24
605499.SH,东鹏饮料,dividend,,2026-09-17 21:29:10,2026-12-17 20:24
"""

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "watchlist_site.csv"
    p.write_text(CSV, encoding="utf-8-sig")
    codes, skipped = smp.load_pool(p)
    check("保留 core/frontier/swing 3 只", codes == ["000063.SZ", "300308.SZ", "688627.SH"], str(codes))
    check("剔除 dividend/sunset 共 3 只", skipped == 3, str(skipped))
    check("茅台被排除", "600519.SH" not in codes)

    # missing path → 明确失败，不得静默回退成全市场
    try:
        smp.load_pool(Path(td) / "nope.csv")
        check("关注池缺失时报错退出", False)
    except SystemExit as e:
        check("关注池缺失时报错退出", "关注池不存在" in str(e))

    # categories 全被剔除 → 空池报错
    p2 = Path(td) / "only_div.csv"
    p2.write_text("code,category\n600519.SH,sunset\n", encoding="utf-8-sig")
    try:
        smp.load_pool(p2)
        check("空池报错退出", False)
    except SystemExit as e:
        check("空池报错退出", "关注池为空" in str(e))

print()
if failures:
    print("结果：FAIL -> %s" % failures)
    sys.exit(1)
print("结果：全部 PASS")
