import re, tushare as ts
tok=None
for line in open('.env'):
    m=re.match(r'\s*TUSHARE_TOKEN\s*=\s*(\S+)', line)
    if m: tok=m.group(1).strip().strip('"').strip("'")
pro=ts.pro_api(tok)
for api in ["cn_house_price","cn_realestate","cn_estate","cn_realsale","cn_invest","cn_industry","cn_sf"]:
    try:
        df=pro.query(api, limit=3)
        print(api, "OK", df.shape, list(df.columns)[:12])
    except Exception as e:
        print(api, "ERR", str(e)[:120].replace("\n"," "))
