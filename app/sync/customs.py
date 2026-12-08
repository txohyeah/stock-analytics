"""东财货物贸易总量及海关月度发布稿。

⚠️ 单位（2026-12-08 更正）：东财 RPT_ECONOMY_CUSTOMS 的 EXIT_BASE / IMPORT_BASE /
   EXIT_ACCUMULATE / IMPORT_ACCUMULATE 原值是**千美元**，不是万美元。字段统一以 `_usd_k`
   命名；历史曾误标 `_usd_wan`，2026-12-08 已在库内 RENAME COLUMN 更正。
   1 亿美元 = 1e5 千美元。
"""
from __future__ import annotations

from datetime import datetime
from html import unescape
import json
import logging
import re
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import pandas as pd
import requests

if TYPE_CHECKING:
    from app.sync.base import Dataset, SyncContext

logger = logging.getLogger(__name__)

SUMMARY_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SEARCH_URL = "https://search-api-web.eastmoney.com/search/jsonp"
SUMMARY_FIELDS = {
    "EXIT_BASE": "export_usd_k",
    "IMPORT_BASE": "import_usd_k",
    "EXIT_BASE_SAME": "export_yoy",
    "IMPORT_BASE_SAME": "import_yoy",
    "EXIT_ACCUMULATE": "export_ytd_usd_k",
    "IMPORT_ACCUMULATE": "import_ytd_usd_k",
    "EXIT_ACCUMULATE_SAME": "export_ytd_yoy",
    "IMPORT_ACCUMULATE_SAME": "import_ytd_yoy",
}
NUMBER = r"\d+(?:\.\d+)?"
YOY = re.compile(rf"^(?:同比)?(?:(增长|减少|下降)({NUMBER})[%％]|与去年同期基本持平)")
ITEMS = {
    ("trade_mode", "total"): {
        "一般贸易": "一般贸易", "加工贸易": "加工贸易", "保税物流": "保税物流",
    },
    ("partner", "total"): {"东盟": "东盟", "欧盟": "欧盟", "美国": "美国", "一带一路": "一带一路"},
    ("entity", "total"): {
        "民营企业": "民营企业", "外资企业": "外商投资企业|外资企业", "国有企业": "国有企业|国企",
    },
    ("goods", "export"): {"机电产品": "机电产品", "劳密产品": "劳密产品|劳动密集型产品", "农产品": "农产品"},
    ("goods", "import"): {"机电产品": "机电产品", "原油": "原油", "农产品": "农产品"},
}
COVERAGE = "东财转载覆盖边界：官方主要特点第5节铁矿砂/煤/天然气/大豆/集成电路逐项量值缺失时不写入"


class ReleaseNotFound(RuntimeError):
    """月末发布稿尚未发布，或已滑出东财检索窗口（约 4 周）。

    与网络/格式异常区分开：前者在每日任务里应静默跳过（否则每月有近十天
    在发布前就报警），后者必须让 sync_run 记 failed。
    """


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fetch_trade_summary(pages: int = 1) -> pd.DataFrame:
    if pages < 1:
        raise ValueError("pages must be positive")
    rows = []
    try:
        for page in range(1, pages + 1):
            response = requests.get(SUMMARY_URL, params={
                "reportName": "RPT_ECONOMY_CUSTOMS", "columns": "ALL", "pageSize": 12,
                "sortColumns": "REPORT_DATE", "sortTypes": -1, "source": "WEB", "client": "WEB",
                "pageNumber": page,
            }, timeout=15)
            response.raise_for_status()
            result = response.json()["result"]
            rows.extend(result["data"])
            if page >= int(result["pages"]):
                break
        frame = pd.DataFrame(rows)
        month = pd.to_datetime(frame["REPORT_DATE"], errors="raise").dt.strftime("%Y%m")
        if month.isna().any():
            raise ValueError("REPORT_DATE 为空")
        frame = frame[list(SUMMARY_FIELDS)].rename(columns=SUMMARY_FIELDS)
        frame = frame.replace("-", None).apply(pd.to_numeric).astype(float)
        frame.insert(0, "month", month)
        frame.insert(3, "trade_balance_usd_k", frame["export_usd_k"] - frame["import_usd_k"])
    except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.warning("东财进出口总量接口异常，检查响应字段和分页：%s", exc)
        raise RuntimeError("东财进出口总量接口请求失败或响应格式异常") from exc
    return frame.assign(source="eastmoney", fetched_at=_now()).drop_duplicates("month")


def _parse_release(text: str, month: str) -> list[dict]:
    rows = {}
    flow = None
    for token in re.split(r"(出口方面|进口方面|[；;。\n])", re.sub(r"[^\S\n]+", "", text)):
        if token in ("出口方面", "进口方面"):
            flow = "export" if token == "出口方面" else "import"
            continue
        for (dimension, item_flow), items in ITEMS.items():
            if dimension == "goods" and flow != item_flow:
                continue
            for item, aliases in items.items():
                # 数量或金额必须紧跟本条名称，防止漏字段时吃到下一项的数字。
                if dimension == "partner":
                    label = (r"对共建[“\"「]?一带一路[”\"」]?国家(?:和地区)?(?:合计)?进出口"
                             if item == "一带一路" else rf"(?:与|对)(?:{aliases})(?:的)?(?:贸易总值|进出口)(?:为)?")
                elif dimension == "goods":
                    label = rf"(?:{aliases})(?:进口量|出口额|进口额|为)?"
                else:
                    label = rf"(?:{aliases})(?:方式)?进出口(?:总值)?(?:为)?"
                match = re.search(rf"{label}({NUMBER})(万亿元|亿元|亿吨|万吨|吨|亿个|万个|个)(?=$|[，,（(])", token)
                if not match:
                    continue
                number, unit = match.groups()
                tail = token[match.end():].lstrip("，,（(")
                change = YOY.match(tail)
                yoy = None
                if change:
                    direction, percent = change.groups()
                    yoy = 0.0 if percent is None else float(percent) * (1 if direction == "增长" else -1)
                is_value = unit in ("万亿元", "亿元")
                key = (dimension, item, item_flow)
                rows.setdefault(key, {
                    "month": month, "stat_type": "ytd", "dimension": dimension, "item": item,
                    "flow": item_flow,
                    "value_cny_yi": float(number) * (10000 if unit == "万亿元" else 1) if is_value else None,
                    "value_yoy": yoy if is_value else None,
                    "qty": None if is_value else float(number), "qty_unit": None if is_value else unit,
                    "qty_yoy": None if is_value else yoy, "note": None,
                    "source_url": None, "fetched_at": None,
                })
    return list(rows.values())


def parse_release(text: str, month: str) -> list[dict]:
    rows = _parse_release(text, month)
    found = {(row["dimension"], row["flow"], row["item"]) for row in rows}
    missing = [
        f"{dimension}/{flow}/{item}"
        for (dimension, flow), items in ITEMS.items()
        for item in items if (dimension, flow, item) not in found
    ]
    logger.warning("%s 缺失维度：%s。%s", month, "、".join(missing) or "无", COVERAGE)
    return rows


def _release_text(html: str, period: str, year: int) -> str:
    # 按段落锚定正文，避免页面模板换掉 ContentBody 时漏抓，或把导航里的摘要当正文。
    html = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", "", html, flags=re.I | re.S)
    paragraphs = [
        unescape(re.sub(r"<[^>]+>", "", part)).strip()
        for part in re.findall(r"<p\b[^>]*>(.*?)</p\s*>", html, flags=re.I | re.S)
    ]
    body = []
    for paragraph in paragraphs:
        if not body:
            compact = re.sub(r"\s+", "", paragraph)
            years = re.findall(r"(\d{4})年", compact)
            if "据海关统计" in compact and re.search(period, compact) and (not years or str(year) in years):
                body.append(paragraph)
        elif re.match(r"[（(]?(?:文章来源|责任编辑|举报)", paragraph):
            break
        elif paragraph:
            body.append(paragraph)
    return "\n".join(body)


def fetch_release(month: str) -> tuple[str, str, str]:
    if not re.fullmatch(r"\d{6}", month):
        raise ValueError(f"无效统计月：{month}，应为 YYYYMM")
    target = datetime.strptime(month, "%Y%m")
    number = target.month
    term = {1: "1月份", 2: "前2个月", 12: "全年"}.get(number, f"前{number}个月")
    chinese = ("一", "两", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
    period = rf"前(?:0?{number}|{chinese[number - 1]})个?月"
    if number == 12:
        period += r"|全年|(?<!\d)12月份"
    if number == 1:
        period += r"|(?<!\d)1月份"
    if number == 2:
        period += r"|1[—–-]2月"
    kind = "cmsArticleWebOld"
    query = {"uid": "", "keyword": f"海关总署 {term} 进出口", "type": [kind],
             "client": "web", "clientType": "web", "clientVersion": "curr",
             "param": {kind: {"searchScope": "default", "sort": "default", "pageIndex": 1,
                              "pageSize": 20, "preTag": "", "postTag": ""}}}
    # 保留百分号编码的空格。此接口对 requests 默认的 '+' 编码会返回空响应。
    encoded = urlencode({"cb": "cb", "param": json.dumps(query, ensure_ascii=False, separators=(",", ":"))},
                        quote_via=quote)
    try:
        # 该接口对 requests 默认 User-Agent 返回 HTTP 200 空正文。
        response = requests.get(f"{SEARCH_URL}?{encoded}", headers={"User-Agent": "stock-analytics/1.0"}, timeout=15)
        response.raise_for_status()
        wrapper = re.fullmatch(r"cb\((.*)\)\s*;?\s*", response.text.strip(), re.S)
        if wrapper is None:
            raise ValueError("JSONP 缺失 cb(...)")
        articles = json.loads(wrapper[1])["result"][kind]
        if not isinstance(articles, list):
            raise ValueError("文章列表格式异常")
    except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
        logger.warning("%s 缺失维度：全部。东财资讯检索失败：%s。%s", month, exc, COVERAGE)
        raise RuntimeError(f"{month} 东财资讯检索失败或 JSONP 格式异常") from exc

    publish_month = (pd.Period(month, freq="M") + 1).strftime("%Y-%m")
    best = None
    best_score = -1
    seen = set()
    for article in articles:
        if not str(article.get("date", "")).startswith(publish_month):
            continue
        parts = urlsplit(article.get("url") or "")
        if parts.scheme not in ("http", "https") or not (parts.hostname or "").endswith(".eastmoney.com"):
            continue
        url = urlunsplit(("https", parts.hostname, parts.path, "", ""))
        if url in seen:
            continue
        seen.add(url)
        try:
            response = requests.get(url, timeout=15)
            response.raise_for_status()
            body = _release_text(response.content.decode("utf-8"), period, target.year)
        except (requests.RequestException, UnicodeError) as exc:
            logger.warning("%s 东财发布稿抓取失败 %s：%s", month, url, exc)
            continue
        if body:
            score = len(_parse_release(body, month))
            if score > best_score:
                best = (unescape(re.sub(r"<[^>]+>", "", article.get("title") or "")), url, body)
                best_score = score
    if best is None:
        raise ReleaseNotFound(f"{month} 东财未找到或未抓到对应海关发布稿正文")
    return best


def _published_summary(start_date: str, end_date: str) -> pd.DataFrame:
    start = pd.Period(start_date[:6], freq="M")
    end = pd.Period(end_date[:6], freq="M")
    current = pd.Period(datetime.now().strftime("%Y%m"), freq="M")
    pages = max(1, (max(current, end).ordinal - start.ordinal) // 12 + 1)
    summary = fetch_trade_summary(pages)
    return summary.loc[summary["month"] <= end_date[:6]]


def _upsert_changed(ctx: SyncContext, dataset: Dataset, frame: pd.DataFrame) -> int:
    from app.sync.base import upsert

    columns = list(frame.columns)
    keys = dataset.unique_columns
    store = ctx.store
    existing = store.column_types(dataset.table_name)
    if not existing and store.driver == "mysql":
        # 自动建表会把文本列映射成 LONGTEXT，MySQL 无法为这些列创建完整唯一键。
        widths = {"month": 6, "stat_type": 8, "dimension": 16, "item": 64, "flow": 8, "url": 512}
        definitions = []
        for column in columns:
            if column in keys:
                sql_type = f"VARCHAR({widths[column]}) COLLATE utf8mb4_bin NOT NULL"
            else:
                sql_type = "DOUBLE" if pd.api.types.is_numeric_dtype(frame[column]) else "LONGTEXT"
            definitions.append(f"`{column}` {sql_type}")
        unique = ", ".join(f"`{key}`" for key in keys)
        store.execute(f"CREATE TABLE IF NOT EXISTS `{dataset.table_name}` "
                      f"({', '.join(definitions)}, UNIQUE ({unique})) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        store.commit()
    if not existing or any(column not in existing for column in columns):
        return upsert(ctx, dataset, frame)

    # SQLite 会把无变化的冲突更新也算入 rowcount。仅在来源字段有变化时刷新抓取时间。
    quote_char = "`" if store.driver == "mysql" else '"'
    projection = ", ".join(f"{quote_char}{column}{quote_char}" for column in columns)
    placeholder = "%s" if store.driver == "mysql" else "?"
    stored = store.query(
        f"SELECT {projection} FROM {quote_char}{dataset.table_name}{quote_char} "
        f"WHERE month BETWEEN {placeholder} AND {placeholder}",
        (frame["month"].min(), frame["month"].max()),
    )
    previous = {}
    for record in stored:
        row = dict(zip(columns, record))
        previous[tuple(row[key] for key in keys)] = row
    changed = []
    for index, row in zip(frame.index, frame.to_dict("records")):
        old = previous.get(tuple(row[key] for key in keys))
        if old is None or any(
            pd.notna(row[column]) and row[column] != old[column]
            for column in columns if column not in keys and column != "fetched_at"
        ):
            changed.append(index)
    return upsert(ctx, dataset, frame.loc[changed])


def sync_cn_trade_summary(ctx: SyncContext, dataset: Dataset, start_date: str, end_date: str,
                          ts_code: str | None) -> tuple[int, int]:
    del ts_code
    summary = _published_summary(start_date, end_date)
    frame = summary.loc[summary["month"] >= start_date[:6]] if ctx.mode == "history" else summary
    if frame.empty:
        raise RuntimeError(f"{dataset.name} {start_date}..{end_date} 无东财总量数据")
    return len(frame), _upsert_changed(ctx, dataset, frame)


def sync_cn_trade_detail(ctx: SyncContext, dataset: Dataset, start_date: str, end_date: str,
                         ts_code: str | None) -> tuple[int, int]:
    from app.sync.registry import get_dataset

    del ts_code
    summary = _published_summary(start_date, end_date)
    if ctx.mode == "history":
        months = sorted(summary.loc[summary["month"] >= start_date[:6], "month"])
    else:
        # 月度发布滞后于统计月，CLI 默认五日窗口可能完全落在尚未发布的月份。
        months = summary["month"].head(1).tolist()
    if not months:
        raise RuntimeError(f"{dataset.name} {start_date}..{end_date} 无东财已发布月")
    fetched = affected = 0
    missing: list[str] = []
    for month in months:
        # macro_monthly 每天跑一次，而发布稿一个月只有一篇：已入库就不再重抓，
        # 免得每天对东财打二十多次请求（2026-12 接入时实测：不跳过会天天重抓）。
        if ctx.mode != "history" and _raw_exists(ctx, month):
            logger.info("%s 发布稿已在库，跳过重抓", month)
            continue
        try:
            title, url, body = fetch_release(month)
        except ReleaseNotFound as exc:
            missing.append(month)
            logger.warning("%s", exc)
            continue
        stamp = _now()
        raw = pd.DataFrame([{"month": month, "url": url, "title": title, "text": body, "fetched_at": stamp}])
        raw_dataset = get_dataset("cn_trade_release_raw")
        raw_affected = _upsert_changed(ctx, raw_dataset, raw)
        if dataset.name == raw_dataset.name:
            fetched += len(raw)
            affected += raw_affected
            continue
        rows = parse_release(body, month)
        if not rows:
            raise RuntimeError(f"{month} 东财海关发布稿无可解析分项：{url}")
        detail = pd.DataFrame(rows).assign(source_url=url, fetched_at=stamp)
        for column in ("value_cny_yi", "value_yoy", "qty", "qty_yoy"):
            detail[column] = detail[column].astype(float)
        fetched += len(detail)
        affected += _upsert_changed(ctx, dataset, detail)
    if missing and fetched == 0:
        if ctx.mode == "history":
            raise RuntimeError(f"{dataset.name} 以下月份在东财检索窗口内找不到发布稿：{','.join(missing)}")
        logger.info("%s 发布稿尚未发布，本轮跳过", ",".join(missing))
    elif missing:
        logger.warning("%s 以下月份未取到发布稿：%s", dataset.name, ",".join(missing))
    return fetched, affected


def _raw_exists(ctx: SyncContext, month: str) -> bool:
    placeholder = "%s" if ctx.store.driver == "mysql" else "?"
    try:
        row = ctx.store.query_one(
            f"select count(*) from cn_trade_release_raw where month = {placeholder}", (month,)
        )
    except Exception:  # 表还没建出来时按"没有"处理，交给后面的 upsert 建表
        return False
    return bool(row and row[0])
