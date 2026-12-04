#!/usr/bin/env python3
"""Locate missing NBS release months by title and ingest validated pending URLs."""
from __future__ import annotations

import argparse
from datetime import datetime
from html import unescape
from http.client import HTTPException
import json
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.db import get_store
from app.sync import nbs
from app.sync.base import SyncContext
from app.sync.registry import DATASETS
from scripts.runtime_paths import data_path  # noqa: E402

SEARCH_URL = "https://api.so-gov.cn/query/s"
MANIFEST = data_path("nbs_backfill_manifest.json")
STRATEGIES = {
    "cn_realestate": nbs.sync_nbs_realestate,
    "cn_house_price": nbs.sync_nbs_house_price,
}


def month_titles(dataset, month):
    year, number = month[:4], int(month[4:])
    if dataset == "cn_house_price":
        return [f"{year}年{number}月份70个大中城市商品住宅销售价格变动情况"]
    historical, modern = "全国房地产开发投资和销售情况", "全国房地产市场基本情况"
    endings = (historical, modern) if year < "2022" else (modern, historical)
    periods = [f"1-{number}月份", f"1-{number}月", f"1—{number}月份", f"1—{number}月"]
    if number == 6:
        periods.append("上半年")
    if number == 12:
        periods.extend(("", "全年"))
    candidates = [f"{year}年{period}{ending}" for ending in endings for period in periods]
    # 2021 年 7—10 月官方标题为「…全国房地产开发投资增长 X%」，不带「和销售情况」
    candidates.extend(f"{year}年{period}全国房地产开发投资" for period in periods)
    return candidates


def parse_search_hit(payload, dataset, month):
    if not isinstance(payload, dict) or not isinstance(payload.get("resultDocs"), list):
        raise ValueError("搜索响应缺少 resultDocs 列表")
    pattern, month_from_title = (
        (nbs.HOUSE_PRICE_TITLE, nbs.house_price_month) if dataset == "cn_house_price"
        else (nbs.REPORT_TITLE, nbs.report_month)
    )
    for item in payload["resultDocs"]:
        data = item.get("data") if isinstance(item, dict) else None
        if not isinstance(data, dict):
            continue
        title, url = data.get("title"), data.get("url")
        if not isinstance(title, str) or not isinstance(url, str):
            continue
        title = nbs.compact(re.sub(r"<[^>]*>", "", unescape(title))).removesuffix("-国家统计局")
        if not pattern.fullmatch(title) or month_from_title(title) != month:
            continue
        url = url.strip()
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        if nbs.official_url(url) and nbs.ARTICLE.fullmatch(urlsplit(url).path.rsplit("/", 1)[-1]):
            return url
    return None


class SearchClient:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), nbs.NbsHttpsHandler(), nbs.NbsRedirectHandler())
        self.next_request = 0.0

    def query(self, title):
        form = urlencode({"qt": title, "siteCode": "bm36000002", "page": 1, "pageSize": 20}).encode()
        request = Request(SEARCH_URL, data=form, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Mozilla/5.0 (compatible; stock-analytics)",
        })
        for attempt, delay in enumerate((3, 9, 0)):
            time.sleep(max(0, self.next_request - time.monotonic()))
            try:
                with self.opener.open(request, timeout=5) as response:
                    payload = json.load(response)
                if not isinstance(payload, dict) or not isinstance(payload.get("resultDocs"), list):
                    raise ValueError("搜索响应缺少 resultDocs 列表")
                return payload
            except (OSError, HTTPException, ValueError):
                if attempt == 2:
                    raise
                self.next_request = time.monotonic() + delay
            finally:
                self.next_request = max(self.next_request, time.monotonic() + 1.5)


def month_range(start, end):
    for value in (start, end):
        if not re.fullmatch(r"[0-9]{6}", value):
            raise ValueError("日期必须使用 YYYYMM")
    first, last = (datetime.strptime(value, "%Y%m").date() for value in (start, end))
    if first > last:
        raise ValueError("--start 必须不晚于 --end")
    months = []
    while first <= last:
        months.append(first.strftime("%Y%m"))
        first = nbs.shift_month(first, 1)
    return months


def stored_months(connection, dataset, start, end):
    execute = connection.execute
    if not execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (dataset,)).fetchone():
        return {}
    expected = 70 if dataset == "cn_house_price" else 1
    return dict(execute(
        f"SELECT month, MIN(source_url) FROM {dataset} WHERE month BETWEEN ? AND ? "
        "GROUP BY month HAVING COUNT(*) = ?", (start, end, expected)
    ).fetchall())


def resolve_months(dataset, months, existing, search):
    records = {}
    unavailable = None
    for month in months:
        url = existing.get(month)
        if dataset == "cn_realestate" and month.endswith("01") and not url:
            records[month] = {"url": None, "result": "no_january_report"}
        elif url:
            records[month] = {"url": url, "result": "already_present"}
        elif unavailable:
            records[month] = {"url": None, "result": "search_error", "error": unavailable}
        else:
            try:
                for title in month_titles(dataset, month):
                    url = parse_search_hit(search(title), dataset, month)
                    if url:
                        break
                records[month] = {"url": url, "result": "located" if url else "not_found"}
            except (OSError, HTTPException, ValueError) as exc:
                records[month] = {"url": None, "result": "search_error", "error": str(exc)}
                if isinstance(exc, URLError) and isinstance(exc.reason, socket.gaierror):
                    unavailable = str(exc)
    return records


def ingest_months(settings, dataset, records, start, end):
    located = {month: record["url"] for month, record in records.items() if record["result"] == "located"}
    if not located:
        return
    store = get_store(settings)
    table = f"{dataset}_pending"
    try:
        store.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            month TEXT NOT NULL, source_url TEXT NOT NULL, PRIMARY KEY (month, source_url)
        )""")
        for month, url in located.items():
            store.execute(f"INSERT INTO {table} VALUES (?, ?) ON CONFLICT DO NOTHING", (month, url))
        store.commit()
        ctx = SyncContext(None, store, settings, enable_fallback=False, mode="history")
        try:
            STRATEGIES[dataset](ctx, DATASETS[dataset], start + "01", end + "01", None,
                                pending_months=set(located))
        except (OSError, ValueError) as exc:
            print(exc, file=sys.stderr)
        written = stored_months(store, dataset, start, end)
        for month in located:
            record = records[month]
            record["result"] = "written" if month in written else "sync_failed"
            if month in written:
                record["url"] = written[month]
    finally:
        store.close()


def write_manifest(dataset, records):
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    manifest.setdefault(dataset, {}).update(records)
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=MANIFEST.parent, encoding="utf-8", delete=False) as output:
        json.dump(manifest, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.write("\n")
    Path(output.name).replace(MANIFEST)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=STRATEGIES, required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        months = month_range(args.start, args.end)
    except ValueError as exc:
        parser.error(str(exc))
    settings = get_settings()
    if settings.db_driver != "sqlite":
        parser.error("统计局历史回填需要 SQLite")
    db = Path(settings.db_sqlite_path)
    existing = {}
    if db.is_file():
        connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            existing = stored_months(connection, args.dataset, args.start, args.end)
        finally:
            connection.close()

    records = resolve_months(args.dataset, months, existing, SearchClient().query)
    if not args.dry_run:
        ingest_months(settings, args.dataset, records, args.start, args.end)
        write_manifest(args.dataset, records)
    for month, record in records.items():
        print(month, record["url"] or "-", record["result"], record.get("error", ""))
    covered = sum(bool(record["url"]) for record in records.values())
    print(f"{args.dataset}: {covered}/{len(months)} 月有 URL")
    return int(any(record["result"] in {"search_error", "not_found", "sync_failed"} for record in records.values()))


if __name__ == "__main__":
    raise SystemExit(main())
