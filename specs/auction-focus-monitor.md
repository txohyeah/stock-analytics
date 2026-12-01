# 竞价聚焦监控(auction-focus)技术方案 v0.2

- **状态**:**已归档不建**（2026-11-04 用户拍板：竞价爆量接力战法证伪放弃（见工作区 memory/2026-11-04/auction-relay-strategy-falsified.md），管线本体一并不做；未写码未验收即搁置，原状态"已过 codex 架构评审(15 条意见,采纳 13/2 轻改),待 2026-11-04 盘前实跑验收"）
- **作者**:韩立,2026-11-03;codex 参与 Sol 档评审
- **存放**:stock-analytics/specs/auction-focus-monitor.md
- **修订记录**:v0.1 初稿 → v0.2 按 codex 评审修订(时序双死线、金额质量硬门槛、run_id 版本化、龙虎榜同步状态、竞价涨停精确判定、推送状态机、验收边界扩充) → 2026-11-04 归档不建
- **关联**:specs/money-flow-indicators.md（已废弃·2026-12-01 清理，随竞价战法一并删除，仅存 git 历史）、板块强度三级管线(digest/procedure/board-strength-three-tier-pipeline.md)

## 0. TL;DR

交易日 **9:25:10**(crontab 9:25 触发+程序内对时)用东财 clist 接口 16 线程并发(实测 0.6s)拉全市场竞价快照 → 竞价强度榜(涨幅≥3% 按竞价金额 Top30,剔 ST/N-C/北交所,竞价涨停单列)→ 本地同花顺成分缓存板块归因 → JOIN 前一交易日龙虎榜(tushare top_list)→ **首报死线 9:26:00** 推飞书+落库;降级链 东财→腾讯→告警,**9:29:30 硬截止**禁止跨入连续竞价。金额口径设质量硬门槛,未验证不发正式金额榜。

## 1. 目标与使用场景

- **核心问题**:开盘竞价强度大的个股属于什么板块 → 当日资金聚焦方向(开盘定式)。
- **龙虎榜结合**(用户明确要求预留):竞价榜个股标注昨日龙虎榜净买额/上榜原因;典型信号 = 昨榜净买 + 今竞价高开 = 接力确认;昨榜 + 今竞价低开 = 兑现/出货。
- **与既有体系关系**:14:30 板块强度推送的姊妹篇;watchlist / 回马枪候选盘中竞价确认(trends2 iscr=1)为 v2 可选扩展。

## 2. 实测证据(2026-11-03 当天全部验证)

| # | 通道/结论 | 实测结果 |
|---|---|---|
| 1 | tushare 竞价接口 | **无**。1.4.29 源码 grep `auction` 零命中;pro 6000 积分亦无 |
| 2 | 东财竞价分时实时性 | `stock_zh_a_hist_pre_min_em` 底层 = `push2.eastmoney.com/api/qt/stock/trends2/get` + `iscr=1`,与东财网页"竞价分时"同源 |
| 3 | 数据三源自洽 | 茅台 11-03:竞价价 1450 = 1 分钟线 09:30 首根 = 日线开盘;竞价额 2.39 亿两源逐位一致 |
| 4 | clist 单请求上限 | pz 服务端硬 cap = **100 只** |
| 5 | clist 并发拉取 | 16 线程 56 页 **0.6s 全 5563 只**(沪深主板+创业板+科创板,不含北交所),连发两轮零异常 |
| 6 | akshare spot_em | 串行 59 页 ~70s,**9:25 窗口不可用**(页间污染) |
| 7 | 腾讯降级源 | `qt.gtimg.cn/q=` 60 只/请求,今开/昨收与东财逐位一致;全市场 99 请求 |
| 8 | 新浪源 | 本机 403,弃用 |
| 9 | 板块成分缓存 | `data/ths_member_cache.json`:2020 板块,2026-10-22 缓存,刷新脚本已有 |
| 10 | 板块黑名单 | `render_strength_board.py` 两层名单(市场风格类+泛化题材类) |

## 3. 时序设计(双死线 + 硬截止)

```
09:25:00  crontab 触发主程序(单实例锁,防 cron 与人工重跑重叠)
          预热:trade_cal 交易日校验 / 加载板块缓存与黑名单 / 打开 DB / 预热股票全集(昨收)
09:25:10  L1 采集启动:clist 16 并发 56 页(实测 0.6s)
          失败 → 5s 间隔快速重试 ×2(至 ~9:25:25)
09:25:30  仍失败 → 切 L2 腾讯:99 请求 16 并发(~10s)
09:25:45  L2 完成 → 首报(标注降级源)
09:26:00  ★ 首报死线:正常/L1/L2 均应在此前送达飞书;
          未成 → 9:26 发"采集失败"告警(简报),进入补报流程
09:26-29:29  补报窗口:继续重试,成功则补发完整榜单
09:29:30  ★ 采集硬截止:此后任何采集到的累计行情禁止写入竞价快照(防跨入连续竞价污染金额),
          只发"今日竞价数据不可用"终报
```

- **cron 精度**:crontab 只有分钟级(9:25:00),程序内 sleep 对时到 9:25:10,记录实际启动时刻。
- **页间时差**:0.6s 并发只证明"采集耗时短",不证明源端各页同步——采集记录起止时间戳;数据就绪判定 = 非空价 + 非零金额占比超阈值 + 与预热全集核对,不达标不判就绪。
- **分页完整性**:按代码去重 + 总数与预热全集核对 + 缺页/重复检测,缺页立即补拉,窗口内补不齐则显式标记不完整(发部分榜+告警,不静默)。
- **交易日判断走 trade_cal**(board_strength 16:00 作业教训复用);节假日拉到旧数据会被拦截。
- ⚠️ **最大假设**(codex 评审定性为全局最大风险):clist f6 在 9:25-9:30 窗口 = 纯竞价成交额。按第 8 节质量硬门槛处理,验证不通过不发布正式金额榜。

## 4. 竞价强度口径 v1

| 规则 | 定义 |
|---|---|
| 剔除 | 名称含 ST/*ST/退;**N/C 标识股**(精确口径:N=上市首日,C=上市次日至第5日;不做宽泛"次新"判定,v2 再议上市 N 日阈值);北交所(fs 天然不含);停牌/无竞价成交(f2 无效或 f6=0,记录状态不剔库) |
| 竞价涨停单列 | **精确判定**:涨停价 = round(昨收 × (1+板宽), 2)(10cm/20cm 按代码段),竞价价 == 涨停价 → 竞价涨停;单列作情绪参考,文案统一"竞价涨停"(不称"一字",未验证全天封死) |
| 榜单 | 竞价涨幅 ≥3%,按竞价金额降序 Top 30(仅当金额质量=verified;未验证时降级按涨幅排序并显著标注) |
| 每行 | 名称 代码 / 竞价涨幅 / 竞价金额 / 板块标签 ≤3 / 【昨龙虎榜 周期+净买±X万】(如有) |
| 宽度行 | 高开≥3% 家数、≥5% 家数、竞价涨停家数;注明统计范围=有效竞价样本(剔停牌/无成交),口径与 Top30 一致 |

## 5. 板块归因(同花顺体系)

- `ths_member_cache.json` 本地匹配 → 过滤两层黑名单。
- **展示口径**:每票取过滤后标签前 3(固定规则:黑名单过滤后按缓存原序)。
- **统计口径**:聚焦板块 = 榜内 30 票**全部过滤后标签**频次 Top5(按票去重计数,同一票同板块只计 1;并列取板内竞价金额合计大者)——展示与统计分离,避免依赖缓存顺序(codex 意见 #14)。
- 大板块(机器人 1240 只)上榜多本身即信号,不修正,输出带"板内上榜家数"。
- 缓存每周周末刷新一次;板块缓存版本号落库,保证事后可解释当日标签。

## 6. 龙虎榜整合(预留设计,用户明确要接)

- **数据源**:tushare `top_list`;同步双时点:T-1 日 17:30 主同步 + **次日 08:45 盘前补查**(防晚间数据未出/不完整)。
- **同步状态机**(codex 意见 #9):`lhb_sync_log(trade_date, status, rows, fetched_at)` 区分 `done / empty(确认无人上榜) / failed(未就绪)`——**"昨日无人上榜"与"同步失败"绝不可混同**;竞价推送时若 status≠done/empty,榜内标注"昨日龙虎榜未就绪",不表现为"都没上榜"。晚间/盘前重试可修订,status 单调推进 failed→done。
- **一票多榜**(codex 意见 #10):不做"净买额最大行"(会产生正偏置:全负时选出卖出最少的行)。规则 = **单日榜优先于三日榜;同周期取净买额绝对值最大行**;标注周期(单日/三日);多榜方向分歧(一正一负)时显式标注"多榜分歧"。不跨榜累加金额。
- **解读辅助**(推送尾行):昨日上榜票今日竞价"高开≥3% X 只 / 低开≤-2% Y 只"(接力/兑现温度计)。
- **v1 不做**:席位画像、知名游资识别、多日累计、东财席位明细(akshare lhb 备用)。

## 7. 数据模型(SQLite `data/auction.db`,独立库)

```sql
-- 每日竞价快照(全市场;按 run 版本化管理,非无条件覆盖)
CREATE TABLE auction_run (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  started_at TEXT NOT NULL, ended_at TEXT,
  src TEXT NOT NULL,             -- 'em'/'qq'
  quality TEXT NOT NULL,         -- 'verified'/'unverified'/'invalid'
  completeness TEXT NOT NULL,    -- 'full'/'partial'
  status TEXT NOT NULL,          -- 'official'(当日正式)/'superseded'/'rejected'
  rule_version TEXT NOT NULL,    -- 口径规则版本
  error TEXT
);
CREATE TABLE auction_snapshot (
  run_id INTEGER NOT NULL,
  ts_code TEXT NOT NULL, name TEXT,
  auction_price REAL, auction_pct REAL,
  auction_amount REAL, auction_vol REAL,   -- 原始量额+单位说明,不做隐式换算
  prev_close REAL, limit_price REAL,       -- 昨收/当日涨停价(复核与精确判板)
  limit_flag TEXT,                         -- 'auction_limit'/''
  exclude_reason TEXT,                     -- 停牌/无成交/无效行情(分类记录)
  captured_at TEXT,                        -- 该页采集时间
  PRIMARY KEY (run_id, ts_code)
);
-- 当日正式版本选择规则:quality=verified 优先 > completeness=full > run_id 最新;
-- 9:30 后重跑只允许 rejected 状态入库,绝不覆盖 official(防降级结果覆盖好数据)

CREATE TABLE lhb_daily (
  trade_date TEXT NOT NULL, ts_code TEXT NOT NULL, name TEXT,
  pct_chg REAL, net_amt_wan REAL, buy_amt_wan REAL, sell_amt_wan REAL,
  reason TEXT NOT NULL,          -- 保留来源原因原文;reason 原文不稳定,主键含之
  list_period TEXT NOT NULL,     -- '1d'/'3d'(榜单周期)
  PRIMARY KEY (trade_date, ts_code, reason, list_period)
);
CREATE TABLE lhb_sync_log (
  trade_date TEXT PRIMARY KEY,
  status TEXT NOT NULL,          -- done/empty/failed(单调推进 failed→done)
  rows INTEGER, fetched_at TEXT, error TEXT
);
CREATE TABLE push_log (
  date TEXT NOT NULL, run_id INTEGER NOT NULL,
  kind TEXT NOT NULL,            -- 'first'/'retry'/'alert'/'final_fail'
  state TEXT NOT NULL,           -- 'pending'/'sent'/'sent_unknown'/'failed'
  content_hash TEXT, error TEXT, pushed_at TEXT,
  PRIMARY KEY (date, run_id, kind)
);
```

- 代码口径统一 ts_code(600519.SH);东财/腾讯代码转换集中一处+单测。
- 推送状态机(codex 意见 #13):**先落库(含待发内容 content_hash)再发送**;飞书成功但响应超时记 `sent_unknown`(v1 接受至多一次重复推送,日志可见,不做消息级去重)。
- 当日 Top30 与实际推送内容随 run 存档(JSON),缓存/规则变更后可解释当日榜单。

## 8. 降级链与风控对策

```
L1 东财 clist 16并发(0.6s) → 5s×2 快速重试 → L2 腾讯 16 并发(~10s)
   → 首报死线 9:26:00;失败告警 → 补报窗口 → 9:29:30 硬截止 → 终报
```

- **金额质量硬门槛**(codex 意见 #4,#全局最大风险):上线首日验证 f6 窗口口径 = 抽查东财 App 9:25 定格值 ±1%;验证通过当日质量=verified 发正式榜;**验证不通过 → 告警"竞价金额未验证"+榜单降级为涨幅排序**,f5×价兜底不得在 f6 失效原因未明时启用(可能与 f6 同源失效)。腾讯源金额同样需独立验证口径,不得因今开/昨收一致而推定金额可信。
- `src_window` 拆分为 `quality`(口径验证状态)/`captured_at`(采集时点)/`src`(来源),不混装。
- **风控定位**(实测):16 并发×2 轮连发零异常;生产频率远低于测试强度。东财风控=临时限流,分钟~小时自愈(10-22 当日自愈为证)。
- 失败必告警不静默;降级推送显式标注数据源;快照落库 = 接口死了历史仍在。

## 9. 交付物

| # | 交付物 | 说明 |
|---|---|---|
| 1 | `scripts/auction_focus.py` | `--run`(正式)/`--pool XXXXXX`(小票池盘后回补,1 分钟线逐票,不落全市场)/`--dry-run`(打印不发) |
| 2 | `scripts/sync_lhb.py` | `--date YYYYMMDD` 龙虎榜同步(17:30 主跑 + 08:45 补查,写 lhb_sync_log) |
| 3 | `tests/test_auction_focus.py` | 代码转换/剔牌/竞价涨停精确判定/归因统计口径/多榜选择规则/T-1 计算/正式版本选择/推送状态机,静态数据驱动 |
| 4 | specs/auction-focus-monitor.md | 本文档 |
| 5 | crontab 两行 | `25 9 * * 1-5` 主任务(程序内对时 9:25:10)/`45 8 * * 1-5` 龙虎榜盘前补查;17:30 龙虎榜主同步并入现有晚间同步链 |
| 6 | 飞书推送 | 与 14:30 板块强度同风格同 channel |

- 竞价窗口数据无法盘后全市场重放,验收以实跑为准;`--pool` 仅供小票池人工核查。

## 10. 验收标准(2026-11-04 盘前实跑,codex 意见 #15 扩充)

| # | 验收项 |
|---|---|
| 1 | 9:25:10 实际启动(±5s),**首报 9:26:00 前送达飞书**(送达时间入 push_log) |
| 2 | 金额抽查:Top 榜 3 只 + 不同市场板块各 1 只 + 低成交额 1 只,对东财 App 9:25 定格值 ±1%;腾讯源单独抽查 |
| 3 | 完整性:与预热股票全集核对,每只票"有效数据或明确状态"二者必居其一;去重后无重复/漏票 |
| 4 | 板块标签无泛化黑名单标签;聚焦板块频次与手工复算一致 |
| 5 | 注入 L1 超时 → L2 顶上且推送标注降级源,耗时 ≤9:25:50 |
| 6 | 龙虎榜:11-03 榜单 17:30 同步 status=done;11-04 榜内标注正确;模拟 status=failed 时推送显示"未就绪"而非"无上榜" |
| 7 | 模拟一票多榜(单日+三日并存):取单日榜、周期标注正确;方向分歧标注正确 |
| 8 | 周六手动触发:trade_cal 拦截静默退出;9:31 后重跑:rejected 入库不覆盖 official |
| 9 | 同日重跑幂等:official 版本数据不变,至多一次重复推送且 push_log 可见 |
| 10 | 9:29:30 后模拟采集返回:被拒写,发终报 |

## 11. 遗留与 v2 议题

1. f6 窗口口径验证是 11-04 首跑第一目标;不通过则金额榜搁置,先跑涨幅榜。
2. 竞价量比(竞价额/近20日均值)基线:≥15 个有效样本后自动启用列;"有效"=quality verified 且 exclude_reason 为空。
3. 盘中撮合过程(9:15-9:25 逐分钟)与回马枪竞价确认:v2,trends2 iscr=1 已验证可用。
4. 开盘啦 240 板块口径归因:需先建个股映射,v2。
5. 次新上市日阈值、一字二次确认(9:35 补推):v2 按实跑观察再定。
