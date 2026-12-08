# 宏观数据集（A+B+C）— 实现文档

> 2026-09-16 落地。起因：中叶投研部 0916 策略篇把 8 月社融写成"预期 2.3 万亿、实际 1.66 万亿、
> 9,000 亿凭空蒸发"，本地无宏观数据无法核对 → 补齐数据层。
> 状态：**A/B/C 已落地并跑通**（D「站点宏观页」待议）。

## 1. 目标

1. 让"研报里的宏观数字"能在本地**逐条核对**，而不是照抄；
2. 建立**预期差**（实际公布值 − 市场预期）这一可量化信号；
3. 提供资金面/杠杆资金日频背景（Shibor、两融、北向）。

## 2. 数据集（`app/sync/registry.py`）

| dataset | 数据源 / 接口 | 表 | 主键 | 策略 | 覆盖（未注明时为 2026-09-16 实测） |
|---|---|---|---|---|---|
| `sf_month` | sf_month | sf_month | month | basic（全量） | 200201 → 202607 |
| `cn_m` | cn_m | cn_m | month | basic（全量） | 197801 → 202607 |
| `cn_cpi` | cn_cpi | cn_cpi | month | basic（全量） | 195112 → **202608** |
| `cn_ppi` | cn_ppi | cn_ppi | month | basic（全量） | 197812 → **202608** |
| `cn_gdp` | cn_gdp | cn_gdp | quarter | basic（全量） | 1952Q4 → 2026Q2 |
| `cn_pmi` | cn_pmi | cn_pmi | month | basic（全量） | 200501 起，预核至 202610 共 262 行 |
| `cn_realestate` | 国家统计局 | cn_realestate | month | nbs_realestate | 201802–202610，97 行 |
| `cn_house_price` | 国家统计局 | cn_house_price | month,city | nbs_house_price | 201801–202610，106 月 × 70 城 |
| `macro_calendar` | eco_cal | macro_calendar | date,time,country,event | macro_calendar | 2018-01-07 → 至今 |
| `shibor` | shibor | shibor | date | date_range | 2018-01-02 → 今日 |
| `margin` | margin | margin | trade_date,exchange_id | date_range | 2018-01-02 → 最新交易日 |
| `moneyflow_hsgt` | moneyflow_hsgt | moneyflow_hsgt | trade_date | date_range | 2018-01-02 → 最新交易日 |

分组（`app/cli.py` GROUPS）：`macro_monthly`（8 个月度序列）、`macro_daily`（日历 + 三个日频）、`macro`（两者）。

### PMI 指数（`cn_pmi`）

Tushare `cn_pmi` 每次拉取全量。每个报告月（`month`，`YYYYMM`）一行，作为 upsert 唯一键。
以下字段以点为单位，按原值入库，不做季节调整，缺值保留 NULL。50 为荣枯线。
2026-11-19 预核覆盖 2005-01 至 2026-10，共 262 行，制造业新订单和产成品库存均为 262 行非空。
`eco_cal` 继续提供 PMI 发布事件、市场预期及预期差所需数据。

| 字段 | 指标 |
|---|---|
| `pmi010000` | 制造业PMI |
| `pmi010400` | 制造业生产 |
| `pmi010500` | 制造业新订单 |
| `pmi010600` | 制造业供应商配送时间 |
| `pmi010700` | 制造业原材料库存 |
| `pmi010800` | 制造业从业人员 |
| `pmi011400` | 制造业产成品库存 |
| `pmi020100` | 非制造业商务活动 |
| `pmi020200` | 非制造业新订单 |
| `pmi030000` | 综合PMI产出 |

### 全国房地产月报（`cn_realestate`）

SQLite 按报告月 `month`（`YYYYMM`）保存一行。`release_date`（`YYYYMMDD`）为发布日，
`source_url` 为统计局报告页，`definition_version` 标识已识别的销售统计口径。
各数值均为可空 REAL，同比以百分数原值保存（例如 −13.7 表示 −13.7%）。

| 全国总计指标 | 绝对量字段 | 单位 | 同比字段（%） |
|---|---|---|---|
| 房地产开发投资 | `investment_ytd` | 亿元 | `investment_ytd_yoy` |
| 房屋施工面积 | `construction_area_ytd` | 万平方米 | `construction_area_ytd_yoy` |
| 房屋新开工面积 | `starts_area_ytd` | 万平方米 | `starts_area_ytd_yoy` |
| 房屋竣工面积 | `completion_area_ytd` | 万平方米 | `completion_area_ytd_yoy` |
| 新建商品房销售面积 | `sales_area_ytd` | 万平方米 | `sales_area_ytd_yoy` |
| 新建商品房销售额 | `sales_amount_ytd` | 亿元 | `sales_amount_ytd_yoy` |
| 商品房待售面积 | `for_sale_area_end` | 万平方米 | `for_sale_area_end_yoy` |
| 房地产开发企业本年到位资金 | `funds_ytd` | 亿元 | `funds_ytd_yoy` |

2 月行保存 1–2 月合报累计，通常无 1 月单报。查询端仅对可加总流量在同年相邻、
同口径且两期数值齐备时派生单月值，3 月可减 1–2 月累计。1–2 月合报留空两个单月，
年初禁止与上年 12 月相减，负差应告警并暂停对应单月值。施工面积是累计覆盖，
待售面积为月末存量，二者均不做单月差分。累计同比直接使用官方发布值。

数据来源为国家统计局「数据发布」索引及归档。优先下载 XLSX 表1，按标题、表头、
单位和八个总计指标校验；附件不可用或校验失败时读取同一期网页表1。双路失败冻结
该期并告警。已发现的失败期进入 `cn_realestate_pending`，补抓成功后退队。
单期事务检查发布日期与定义版本，旧版不覆盖新版，空值沿用旧值。
HTTPS 限制在统计局域名，连接/读取超时 5/15 秒，串行请求至少间隔 1.5 秒。
429、5xx 和超时最多重试两次（3/9 秒），优先按 `Retry-After` 等待。

`macro_monthly` 沿用 21:40 调度，日常扫描北京时间本月及前两个月，并重试已发现的
积压期，抓取软预算为五分钟。未发布月份可无新增。历史模式用
`sync cn_realestate --history --start YYYYMMDD --end YYYYMMDD` 指定报告月窗口，
缺失期写入失败记录。

### 70 城房价月报（`cn_house_price`）

SQLite 主键为 `(month, city)`，报告月用 `YYYYMM`，城市按官方名称去排版空白。
`release_date`（`YYYYMMDD`）记录发布日期，`source_url` 记录官方报告页。

| REAL 字段 | 官方总指数 |
|---|---|
| `new_yoy_index` | 新建商品住宅同比，上年同月 = 100 |
| `new_mom_index` | 新建商品住宅环比，上月 = 100 |
| `used_yoy_index` | 二手住宅同比，上年同月 = 100 |
| `used_mom_index` | 二手住宅环比，上月 = 100 |

只使用 HTML 表1和表2，展开左右两栏。面积分类表跳过，累计平均列只用于核对重复表。
新房和二手房各需恰好 70 个不同城市，城市集合须一致，同期重复表须逐值一致。
整期校验成功后在一个事务内写入指数原值，涨跌幅由查询端按指数减 100 计算。
校验不通过时整期冻结、告警并保留旧行。已发现的失败期通过
`cn_house_price_pending` 记录供日常补抓。抓取、限流、历史参数和调度沿用全国地产。
1 月有独立月报，两栏各为城市、环比及同比。从 2026 年 1 月开始，统计局采用 2025 年
作为新一轮对比基期并调整权数，`definition_version` 标记为 `nbs-70city-v2`，
此前报告使用 `nbs-70city-v1`。

### 国家统计局历史回填通道

官方分页索引的早期覆盖止于 2021 年 11 月。更早报告位于 2023-02-03 网站迁移批次，
可用 `scripts/backfill_nbs_history.py --dataset cn_realestate|cn_house_price --start YYYYMM --end YYYYMM`
按缺失月调用统计局站内搜索 `POST https://api.so-gov.cn/query/s`（站点代码 `bm36000002`）。
按精确标题检索并核对报告年月及官方正文域名，每次请求至少间隔 1.5 秒，失败最多重试两次，
退避 3 秒和 9 秒。全国地产 1 月无独立月报，2 月仍按 1–2 月合报入库。

`--dry-run` 只打印映射和缺期原因，允许只读检查现有月份。正式回填把找到的缺期 URL
写入对应的待补表，由现有历史策略仅处理这些月份，并将 URL 与处理结果记录到
`data/nbs_backfill_manifest.json`。日常同步沿用发布索引。迁移正文的 `release_date`
取网页显示的原发布日期，无法确认时该期冻结。

旧版全国地产 HTML 表1接受「比上年增长（%）」列，无附件时直接读 HTML。旧版房价以
双栏 8 列的总指数表识别新房及二手房，跳过 15 城对比和面积分类表。识别并校验定基列
及其比较基数，重复副本仍须逐值一致。入库只取环比和同比原值。

## 3. 发布日历口径

1. **eco_cal 单次最多 100 行**，区间一宽就被**静默截断**（一次查 2024-01..2026-09 只回来 100 行）
   → `sync_macro_calendar` 按**自然月分块**，触到 100 行再自动拆半月。别删这段分块逻辑。
2. **value / fore_value / pre_value 是带单位后缀的字符串**：`1,660.0B`（十亿）、`3.438T`（万亿）、
   `-9.20M`（百万）、`7.5%`（百分点）、`52.2`（无单位）。落表时解析出 `value_num` / `fore_num` /
   `pre_num` 与预期差 `surprise`，并保留原始字符串与 `unit`（**跨事件比较前先看 unit**）。
3. **country / currency 字段不可靠**：传 `country='中国'` 仍会回来"澳大利亚出口月率""英国贸易帐"
   这类行，且它们的 country/currency 也被标成 `中国`/`CNY`（2853 行里 105 行、33 个事件）
   → 用事件标题的**「中国」前缀**收口过滤（`filter_cn_events`）。

补充：`pre_value` 语义 = **上月实际**（6→7、5→6 月传接自洽），但 2026-09-14 那行社融的
pre_value=660.0B 对不上 7 月实际的 1,410.0B（疑数据源脏行）→ 别把 pre_value 当"上月值"无脑用。

4. **前瞻窗口**：eco_cal 含**未来已排期**的发布（值为空，如"中国央行贷款市场报价利率(LPR)(九月)"）。
   `sync_macro_calendar` 每次实际拉取 `[start, max(end, 今天+45天)]`，
   否则 5 天回看的增量窗口**永远看不到未来事件**；事件公布后同主键行被 upsert 补上实际值。

## 4. 调度（北京时间）

```
10 20 * * 1-5  run_sync.sh market          # 原有：行情/财务
30 21 * * *    run_sync.sh macro_daily     # 日历 + shibor/两融/北向（不判交易日，宏观周末也发）
40 21 * * *    run_sync.sh macro_monthly   # 六组月度/季度序列全量刷新
```

站点宏观同步每天 21:50 运行，读取当晚已写入本地库的数据。

月度序列不加日期参数：实测 `sf_month` 传 `start_month` 会被忽略、仍返回全量（295 行），
全量只有几百行，每天重拉 + 幂等 upsert 反而最稳。

## 5. 常用命令

```bash
cd /home/application/stock-analytics && source venv/bin/activate
python -m app.cli sync macro_monthly --history                 # 全量刷新月度序列
python -m app.cli sync macro_calendar --start 20180101 --end 20260916 --history
python -m app.cli sync macro_daily                             # 5 天增量（cron 同款）
./venv/bin/python tests/test_macro_parse.py                    # 解析/分块/过滤回归测试
```

### 预期差怎么查（SQL）

```sql
-- 最新一次社融/信贷的预期差（注意 unit：B=十亿）
select date, event, value, fore_value, surprise/1e9 as surprise_十亿
from macro_calendar
where event like '中国社会融资%' order by date desc limit 6;
```

⚠️ `shibor` 表的隔夜利率列名是 SQLite 保留字 `on`，必须加双引号：
`select date, "on" from shibor order by date desc limit 1;`
另：`moneyflow_hsgt.north_money` 单位是**万元**（/1e4 得亿元），`margin.rzye` 单位是**元**（/1e8 得亿元）。

## 6. 首次核对结论（0916 策略篇）

| 项目 | 研报/爆款文 | 本地实测（macro_calendar） | 判定 |
|---|---|---|---|
| 8 月社融实际 | 1.66 万亿 | 1,660.0B = 1.66 万亿 | ✅ |
| 8 月信贷实际 | 600 亿 | 60.0B = 600 亿 | ✅ |
| 社融市场预期 | 2.3 万亿 | **2,040.0B = 2.04 万亿** | ❌ 文中偏高 |
| 信贷市场预期 | 3,800 亿 | **480.0B = 4,800 亿** | ❌ 文中偏低 |
| "9,000 亿凭空蒸发" | 说成预期差 | **同比少增**：2025-08 社融 2.566 万亿 − 1.66 万亿 = **9,060 亿** | ⚠️ 口径混用 |

真实的预期差：信贷 **−4,200 亿**（最差）、社融 **−3,800 亿**。
反面证据（原文未提）：PPI **+3.8%** 同比转正（超预期 +0.2pct）、工业增加值 +5.2%（超预期）、
出口 +25.0%（符合预期）。

## 7. 未覆盖（缺口）

- **信贷分项**（居民 −2,029 亿、企业中长贷 3,200 亿）：tushare 无接口，需爬央行官网；
- **中债国债收益率曲线** `yc_cb`：token 无权限；
- `shibor_lpr`：有权限但**频次 1 次/小时**，未纳入定时。

---

## 8. 外部条件变量（0916 新增：原油 / 美债 / 汇率）

站点"框架条件变量体检"要能对账文章《产业投资框架》第 1 节定下的触发条件
（布伦特连续 30 个交易日站稳 95 美元 → 场景 B），所以补了三个 dataset。

| dataset | api_name | 表 | 主键 | 源 | 缺口/坑 |
|---|---|---|---|---|---|
| `oil_global` | —（非 tushare） | `oil_global(symbol=BRENT/WTI, date, open, high, low, close, volume, source)` | (symbol, date) | **新浪财经全球期货日线** | 必须带 `Referer: https://finance.sina.com.cn`，否则 403 |
| `us_tycr` | `us_tycr` | `us_tycr(date, y2, y10, …)` | (date,) | tushare 美国国债收益率曲线 | `date` 是 **YYYYMMDD**，非 ISO |
| `fx_daily` | `fx_daily` | `fx_daily(ts_code, trade_date, bid_close, …)` | (ts_code, trade_date) | tushare 外汇日线（`USDCNH.FXCM`） | 同 YYYYMMDD |

**为什么外盘原油不用 tushare（2026-09-16 实测）**：

- `fut_daily(ts_code='SC.INE')` 只有**国内**原油（人民币元/桶，含关税+消费税，与布伦特有系统性价差，**不能直接当布伦特用**）；
- `index_global` 只覆盖全球股指（HSI/SPX/N225…共 22 个代码），**没有任何原油**；
- `fut_basic(exchange='IPE' / 'NYMEX')` 返回空 → 外盘期货根本无权限。

→ 改用新浪（公开、免鉴权、**含 2016 年至今全历史**，日线一次 HTTP 拉全量）：
`app/sync/oil.py::sync_sina_oil`，strategy 名 `sina_oil`（对应 `app/sync/base.py::STRATEGIES`）。
落库 symbol 统一 `BRENT` / `WTI`；单次只 upsert 最近 400 天（`MIN_LOOKBACK_DAYS`），
`--history --start 20160101` 才会灌全历史。

**oil_global.date 是 ISO（2026-09-16）**，与 tushare 的 YYYYMMDD 不同 ——
下游（`projects/stocks-site/scripts/sync_macro.py`）比对日期时要转换，别直接字符串比较。

**核对（0916）**：布伦特连续 **12** 个交易日收盘 ≥95（2026-09-01 起），最新 107.76（09-16）；
美债 10Y 年内 3.97%（1 月）→ **5.00%**（09-15）、2Y 4.67%；USDCNH 6.7126。

## 海关货物贸易总量与累计分项

三张表随 `macro_monthly` 同步并纳入 `macro` 消费库。统计月用 `YYYYMM`。常规同步每次取东财总量最新一期，并只抓"最新已公布月"的发布稿；该月原文入库后不再重抓（`macro_monthly` 每天跑，重抓一天二十多次请求）。历史模式按请求区间逐月回补，个别月份缺稿只告警并继续，整段无一篇可取时才报失败。

> **检索窗口限制**：东财资讯检索只覆盖最近约 4 周的稿件，早于此的月份无法回补
> （例如 2026-12-07 实测：202610 能取到，202609 已取不到）。因此月度任务是
> "发布后尽快入库"，漏跑超过一个月就补不回来，需手工补录或换官方源。
> 这也意味着首次接入只能拿到当前最新一个月，历史分项不再追溯。

| 表 | 数据源 | 统计口径与单位 |
|---|---|---|
| `cn_trade_summary` | 东财宏观接口 `RPT_ECONOMY_CUSTOMS` | 出口、进口和差额为单月**千美元**（`*_usd_k`；2026-12-08 更正，此前误标为万美元），差额等于出口减进口。带 `_ytd` 的字段为年初至当月累计，同比字段单位为 %。 |
| `cn_trade_detail` | 东财资讯按累计报告期检索海关统计转载稿，按可解析分项数选择正文 | 贸易方式、贸易伙伴、外贸主体及进出口重点商品均为年初至当月累计（`stat_type=ytd`）。金额统一为人民币亿元，数量保留原单位，金额和数量同比单位均为 %。同比原文缺失时留空。 |
| `cn_trade_release_raw` | 同一东财资讯转载稿 | 以统计月和 URL 存标题、去标签正文及抓取时间，供解析核对。 |

2026 年 11 月 10 日的转载稿缺少海关官方「主要特点」第 5 节中铁矿砂、煤、天然气、大豆、集成电路的逐项量值。原文缺失的分项不入库，也不估算。分项解析日志用 `缺失维度` 列出缺项并提示此覆盖边界。

东财接口返回失败或字段变动时，检查同步日志中的总量接口 warning。文章改版、正文定位失败或分项减少时，核对检索、抓取与 `缺失维度` warning。用 `python tests/test_customs_parse.py` 验证固定正文样本，再实抓当月转载稿比较分项；固定样本用于检测解析回归，实抓用于检测外部接口和文章版式变化。
