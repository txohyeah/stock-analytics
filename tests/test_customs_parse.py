#!/usr/bin/env python3
"""东财海关发布稿的离线解析回归测试。"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sync.customs import parse_release


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


if __name__ == "__main__":
    fixture = Path(__file__).with_name("fixtures") / "customs_release_20261110.txt"
    rows = parse_release(fixture.read_text(encoding="utf-8"), "202610")
    by_item = {(row["item"], row["flow"]): row for row in rows}
    check(len(rows) == len(by_item) == 16, "真实正文覆盖四个维度，业务键唯一")
    for item, flow, value, yoy in [
        ("一般贸易", "total", 268000, 13.2),
        ("加工贸易", "total", 89200, 28.4),
        ("保税物流", "total", 76900, 44.1),
        ("机电产品", "import", 81700, 35),
        ("农产品", "import", 12900, 4.6),
        ("农产品", "export", 6220.8, 3.9),
    ]:
        row = by_item[item, flow]
        check((row["value_cny_yi"], row["value_yoy"]) == (value, yoy), f"{flow}/{item} 金额单位与同比")
    oil = by_item["原油", "import"]
    check((oil["qty"], oil["qty_unit"], oil["qty_yoy"]) == (4.0, "亿吨", -15.1), "减少取负")
    check(oil["value_cny_yi"] is None and oil["value_yoy"] is None, "数量同比与金额同比独立")
    omitted = ("铁矿砂", "煤", "天然气", "大豆", "集成电路")
    check(all(row["item"] not in omitted for row in rows), "转载缺项不编造")

    example = (
        "一般贸易进出口，增长1%，加工贸易进出口2亿元，与去年同期基本持平；"
        "保税物流进出口3亿元，-。进口方面，原油4亿吨，下降5%；农产品6亿元。"
    )
    subset = {row["item"]: row for row in parse_release(example, "202610")}
    check(subset["加工贸易"]["value_yoy"] == 0, "持平取零")
    check(subset["原油"]["qty_yoy"] == -5, "下降取负")
    check(subset["保税物流"]["value_yoy"] is None and subset["农产品"]["value_yoy"] is None, "横线和缺失留空")
    check("一般贸易" not in subset and subset["加工贸易"]["value_cny_yi"] == 2, "缺项不借相邻数字")
    print("ALL PASS")
