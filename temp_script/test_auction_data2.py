# 二轮:正确签名重试盘前竞价接口 + 日线交叉核对
import akshare as ak
import pandas as pd

pd.set_option("display.width", 220)
pd.set_option("display.max_columns", 30)

CODE = "600519"
TODAY = "2026-11-03"

print("=" * 70)
print("通道1重试: stock_zh_a_hist_pre_min_em(symbol, start_time, end_time)")
print("=" * 70)
try:
    df = ak.stock_zh_a_hist_pre_min_em(symbol=CODE, start_time="09:15:00", end_time="09:26:00")
    print(f"rows={len(df)}, columns={list(df.columns)}")
    # 只筛今天的
    df["时间"] = df["时间"].astype(str)
    dft = df[df["时间"].str.startswith(TODAY)]
    print(f"今日 rows={len(dft)}")
    print(dft.tail(10).to_string())  # 9:25 定格值
except Exception as e:
    print(f"FAIL: {type(e).__name__}: {e}")

print()
print("=" * 70)
print("通道3重试: 日线核对(开盘价/总成交额), 日期格式 20261103")
print("=" * 70)
try:
    df3 = ak.stock_zh_a_hist(symbol=CODE, period="daily", start_date="20261103", end_date="20261103")
    print(df3.to_string())
except Exception as e:
    print(f"FAIL: {type(e).__name__}: {e}")
