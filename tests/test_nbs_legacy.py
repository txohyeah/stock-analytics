#!/usr/bin/env python3
"""Offline regressions for migrated NBS reports and history search."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.db import get_store
from app.sync import nbs
from app.sync.base import SyncContext
from app.sync.registry import DATASETS
from scripts import backfill_nbs_history as backfill

FIXTURES = Path(__file__).with_name("fixtures")
PRICE = (FIXTURES / "nbs-legacy-house-price.html").read_bytes().split(b"<!-- next-report -->")
ESTATE = (FIXTURES / "nbs-legacy-realestate-201812.html").read_bytes()
JAN_URL = nbs.ARCHIVE + "202302/t20230203_1899851.html"
ESTATE_URL = nbs.ARCHIVE + "202302/t20230203_1900208.html"
SEARCH_RESPONSE = {"resultDocs": [
    {"data": {"title": "2019年1月份70个大中城市商品住宅销售价格变动情况", "url": JAN_URL}},
    {"data": {"title": "2018年1月份70个大中城市商品住宅销售价格变动情况",
              "url": "https://stats.gov.cn.example.invalid/t20230203_1899851.html"}},
    {"data": {"title": "<em>2018年1月份</em>70个大中城市商品住宅销售价格变动情况", "url": JAN_URL}},
]}


class NbsLegacyTest(unittest.TestCase):
    def test_legacy_prices(self):
        cases = [
            ("201801", (98.8, 100.2, 96.9, 99.4)),
            ("201802", (99.7, 99.7, 95.4, 99.5)),
            ("201912", (104.8, 100.4, 99.5, 100.6)),
        ]
        for (month, expected), fixture in zip(cases, PRICE, strict=True):
            with self.subTest(month=month):
                page = nbs.ReleasePage(fixture)
                self.assertEqual([len(table) for table in page.tables], [17, 37, 38 if month == "201912" else 37, 73])
                prices = nbs.parse_house_price(page, month)
                self.assertEqual(len(prices), 70)
                self.assertIn(("北京", *expected), prices)

    def test_duplicate_legacy_tables_consistent_or_rejected(self):
        report = nbs.ReleasePage(PRICE[0])
        originals = nbs.parse_house_price(report, "201801")
        report.tables.extend(report.tables[1:3])
        self.assertEqual(nbs.parse_house_price(report, "201801"), originals)
        report.tables[-1] = [list(row) for row in report.tables[-1]]
        report.tables[-1][2][3] = ("150", "1", "1")
        with self.assertRaisesRegex(ValueError, "重复表数值不一致"):
            nbs.parse_house_price(report, "201801")

    def test_legacy_realestate_html_and_original_release_date(self):
        fetch = Mock(return_value=ESTATE)
        row = nbs.fetch_report(fetch, ESTATE_URL, "201812")
        fetch.assert_called_once_with(ESTATE_URL)
        expected = (120264, 9.5, 822300, 5.2, 209342, 17.2, 93550, -7.8,
                    171654, 1.3, 149973, 12.2, 52414, -11, 165963, 6.4)
        self.assertEqual(tuple(row[column] for column in nbs.COLUMNS), expected)
        self.assertEqual(row["release_date"], "20190121")
        self.assertTrue(nbs.table_header(("指标", "绝对量", "比上年增长")))

    def test_search_hit_validates_period_and_official_url(self):
        self.assertIsNone(backfill.parse_search_hit(
            {"resultDocs": SEARCH_RESPONSE["resultDocs"][:2]}, "cn_house_price", "201801"
        ))
        self.assertEqual(backfill.parse_search_hit(SEARCH_RESPONSE, "cn_house_price", "201801"), JAN_URL)
        self.assertIsNone(backfill.parse_search_hit(SEARCH_RESPONSE, "cn_house_price", "201802"))

    def test_search_post_uses_serial_retry_backoff(self):
        client = backfill.SearchClient()
        response = Mock()
        response.__enter__ = Mock(side_effect=lambda: StringIO('{"resultDocs": []}'))
        response.__exit__ = Mock(return_value=False)
        client.opener = Mock()
        client.opener.open.side_effect = [URLError("temporary"), URLError("temporary"), response, response]
        now = 10.0

        def advance(seconds):
            nonlocal now
            now += seconds

        with patch.object(backfill.time, "monotonic", side_effect=lambda: now), patch.object(
            backfill.time, "sleep", side_effect=advance
        ) as sleep:
            self.assertEqual(client.query("精确标题"), {"resultDocs": []})
            self.assertEqual(client.query("下一条"), {"resultDocs": []})
        self.assertEqual([item.args[0] for item in sleep.call_args_list], [0, 3, 9, 1.5])
        request = client.opener.open.call_args_list[0].args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(parse_qs(request.data.decode()), {
            "qt": ["精确标题"], "siteCode": ["bm36000002"], "page": ["1"], "pageSize": ["20"],
        })

    def test_exact_title_variants(self):
        titles = backfill.month_titles("cn_realestate", "201812")
        self.assertIn("2018年1-12月全国房地产开发投资和销售情况", titles)
        self.assertIn("2018年1-12月份全国房地产开发投资和销售情况", titles)
        self.assertTrue(backfill.month_titles("cn_realestate", "202204")[0].endswith("全国房地产市场基本情况"))

    def test_dry_run_never_fetches_report_or_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(tushare_token="", db_sqlite_path=str(Path(directory) / "stocks.db"))
            manifest = Path(directory) / "manifest.json"
            stdout = StringIO()
            with (
                patch.object(backfill, "get_settings", return_value=settings),
                patch.object(backfill, "MANIFEST", manifest),
                patch.object(backfill.SearchClient, "query", return_value=SEARCH_RESPONSE) as search,
                patch.object(nbs.NbsFetcher, "fetch") as fetch,
                redirect_stdout(stdout),
            ):
                self.assertEqual(backfill.main(["--dataset", "cn_house_price", "--start", "201801",
                                               "--end", "201801", "--dry-run"]), 0)
            search.assert_called_once()
            fetch.assert_not_called()
            self.assertIn(JAN_URL, stdout.getvalue())
            self.assertFalse(Path(settings.db_sqlite_path).exists())
            self.assertFalse(manifest.exists())

    def test_pending_only_sync_uses_located_month_and_retires_url(self):
        settings = Settings(tushare_token="", db_sqlite_path=":memory:")
        store = get_store(settings)
        self.addCleanup(store.close)
        ctx = SyncContext(None, store, settings, mode="history")
        store.execute("CREATE TABLE cn_house_price_pending (month TEXT, source_url TEXT, PRIMARY KEY(month, source_url))")
        store.execute("INSERT INTO cn_house_price_pending VALUES (?, ?)", ("201801", JAN_URL))
        store.commit()
        with patch.object(nbs.NbsFetcher, "fetch", return_value=PRICE[0]) as fetch:
            self.assertEqual(nbs.sync_nbs_house_price(
                ctx, DATASETS["cn_house_price"], "20180101", "20180228", None, pending_months={"201801"}
            ), (70, 70))
        fetch.assert_called_once_with(JAN_URL)
        self.assertEqual(store.query("SELECT * FROM cn_house_price_pending"), [])
        self.assertEqual(store.query_one("SELECT DISTINCT release_date FROM cn_house_price"), ("20180224",))

    def test_backfill_writes_manifest_and_only_fetches_located_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(tushare_token="", db_sqlite_path=str(Path(directory) / "stocks.db"))
            manifest = Path(directory) / "manifest.json"
            with (
                patch.object(backfill, "get_settings", return_value=settings),
                patch.object(backfill, "MANIFEST", manifest),
                patch.object(backfill.SearchClient, "query", return_value=SEARCH_RESPONSE),
                patch.object(nbs.NbsFetcher, "fetch", return_value=PRICE[0]) as fetch,
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(backfill.main(["--dataset", "cn_house_price", "--start", "201801",
                                               "--end", "201802"]), 1)
            fetch.assert_called_once_with(JAN_URL)
            records = json.loads(manifest.read_text())["cn_house_price"]
            self.assertEqual(records["201801"], {"url": JAN_URL, "result": "written"})
            self.assertEqual(records["201802"], {"url": None, "result": "not_found"})

    def test_realestate_calendar_marks_january_as_no_report(self):
        months = backfill.month_range("201801", "202110")
        records = backfill.resolve_months("cn_realestate", months, {}, lambda _: {"resultDocs": []})
        self.assertEqual(len(records), 46)
        self.assertEqual([month for month, record in records.items() if record["result"] == "no_january_report"],
                         ["201801", "201901", "202001", "202101"])


if __name__ == "__main__":
    unittest.main()
