import re, tushare as ts
tok=None
for line in open('.env'):
    m=re.match(r'\s*TUSHARE_TOKEN\s*=\s*(\S+)', line)
    if m: tok=m.group(1).strip().strip('"').strip("'")
pro=ts.pro_api(tok)
df=pro.query("cn_pmi")
print("rows", len(df), "months", df.month.min(), df.month.max())
for c in ["pmi010000","pmi010200","pmi010800","pmi020100","pmi030000"]:
    s=df[c]
    print(c, "non-null", int(s.notna().sum()), "first_ok", df.loc[s.notna(),"month"].min(), "last_ok", df.loc[s.notna(),"month"].max())
print(df[["month","pmi010000","pmi010200","pmi010800"]].head(6).to_string())
