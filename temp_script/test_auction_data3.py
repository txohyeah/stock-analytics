# 三轮:全市场竞价扫描可行性——spot_em 一次快照含"今开"=竞价撮合价
import akshare as ak
import pandas as pd

pd.set_option("display.width", 220)
spot = ak.stock_zh_a_spot_em()
print(f"全市场 rows={len(spot)}")
cols = ["代码", "名称", "最新价", "涨跌幅", "今开", "昨收", "成交量", "成交额", "量比"]
spot_f = spot[cols].copy()
for c in ["最新价", "今开", "昨收", "成交量", "成交额", "量比"]:
    spot_f[c] = pd.to_numeric(spot_f[c], errors="coerce")
spot_f = spot_f.dropna(subset=["今开", "昨收"])
spot_f = spot_f[spot_f["昨收"] > 0]
spot_f["竞价涨幅%"] = (spot_f["今开"] / spot_f["昨收"] - 1) * 100

print("\n竞价涨幅分布:")
print(f"  高开>5%: {(spot_f['竞价涨幅%']>5).sum()} 只")
print(f"  高开2~5%: {((spot_f['竞价涨幅%']>2)&(spot_f['竞价涨幅%']<=5)).sum()} 只")
print(f"  低开<-5%: {(spot_f['竞价涨幅%']<-5).sum()} 只")

print("\n今日竞价高开前8(非ST):")
top = spot_f[(spot_f["竞价涨幅%"]>5) & (~spot_f["名称"].str.contains("ST"))].nlargest(8, "竞价涨幅%")
print(top[cols+["竞价涨幅%"]].to_string(index=False))

# 抽一只高开票,看 1 分钟线能否取到其竞价量
c = top.iloc[0]["代码"]
print(f"\n抽样核对 {c} 1分钟线 09:30 首根(=竞价量):")
m = ak.stock_zh_a_hist_min_em(symbol=c, period="1", start_date="2026-11-03 09:00:00", end_date="2026-11-03 09:35:00", adjust="")
print(m.head(2).to_string())
