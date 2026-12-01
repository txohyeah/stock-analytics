# 实测:当天(2026-11-03)集合竞价数据可否事后获取
# 防的是 2026-09-18 "竞价数据缺失故回马枪放弃回测"的旧结论——需重新验证
import akshare as ak
import pandas as pd

pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 30)

CODE = "600519"  # 贵州茅台,流动性好,竞价必有量
TODAY = "2026-11-03"

print("=" * 70)
print("通道1: ak.stock_zh_a_hist_pre_min_em 东财盘前竞价分时 (9:15-9:25)")
print("=" * 70)
try:
    df = ak.stock_zh_a_hist_pre_min_em(
        symbol=CODE, start_date=f"{TODAY} 09:00:00", end_date=f"{TODAY} 09:30:00"
    )
    print(f"rows={len(df)}")
    print(df.head(3).to_string())
    print("...")
    print(df.tail(8).to_string())  # 尾部即 9:25 撮合定格值
except Exception as e:
    print(f"FAIL: {type(e).__name__}: {e}")

print()
print("=" * 70)
print("通道2: ak.stock_zh_a_hist_min_em 东财1分钟K线 (看09:30首根含竞价量口径)")
print("=" * 70)
try:
    df2 = ak.stock_zh_a_hist_min_em(
        symbol=CODE, period="1",
        start_date=f"{TODAY} 09:00:00", end_date=f"{TODAY} 09:35:00",
        adjust="",
    )
    print(f"rows={len(df2)}")
    print(df2.head(6).to_string())
except Exception as e:
    print(f"FAIL: {type(e).__name__}: {e}")

print()
print("=" * 70)
print("通道3: 同一只票竞价定格 vs 日线开盘价/量 交叉核对")
print("=" * 70)
try:
    df3 = ak.stock_zh_a_hist(symbol=CODE, period="daily", start_date=TODAY, end_date=TODAY)
    print(df3.to_string())
except Exception as e:
    print(f"FAIL: {type(e).__name__}: {e}")
