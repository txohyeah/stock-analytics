import os, re, tushare as ts
tok=None
for line in open('.env'):
    m=re.match(r'\s*TUSHARE_TOKEN\s*=\s*(\S+)', line)
    if m: tok=m.group(1).strip().strip('"').strip("'")
print("token_loaded:", bool(tok))
pro=ts.pro_api(tok)
for api in ["cn_pmi"]:
    try:
        df=pro.query(api, limit=5)
        print(api, "OK", df.shape, list(df.columns)[:15])
        print(df.head(3).to_string())
    except Exception as e:
        print(api, "ERR", str(e)[:200])
