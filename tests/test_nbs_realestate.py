#!/usr/bin/env python3
"""Offline tests for the national NBS real estate sync."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import cli
from app.config import Settings
from app.db import get_store
from app.sync import nbs
from app.sync.base import SyncContext, run_dataset
from app.sync.registry import DATASETS

FIXTURES = Path(__file__).with_name("fixtures")
OCT = nbs.ARCHIVE + "202611/t20261116_1965840.html"
SEP = nbs.ARCHIVE + "202610/t20261019_1965615.html"
FEB = nbs.ARCHIVE + "202603/t20260316_1962785.html"
XLSX = nbs.ARCHIVE + "202611/P020261116319508655219.xlsx"
OCT_HTML = (FIXTURES / "nbs-realestate-202610.html").read_bytes()
SEP_HTML = (FIXTURES / "nbs-realestate-202609.html").read_bytes()
OCT_XLSX = (FIXTURES / "nbs-realestate-202610.xlsx").read_bytes()
EXPECTED = {
    "investment_ytd": 57215, "investment_ytd_yoy": -21.6,
    "construction_area_ytd": 568164, "construction_area_ytd_yoy": -13.0,
    "starts_area_ytd": 37036, "starts_area_ytd_yoy": -24.4,
    "completion_area_ytd": 25544, "completion_area_ytd_yoy": -26.6,
    "sales_area_ytd": 61358, "sales_area_ytd_yoy": -13.7,
    "sales_amount_ytd": 58550, "sales_amount_ytd_yoy": -14.3,
    "for_sale_area_end": 74412, "for_sale_area_end_yoy": -1.7,
    "funds_ytd": 61530, "funds_ytd_yoy": -21.9,
}


def index(url, month):
    return f'<a href="{url}">2026年1—{month}月份全国房地产市场基本情况</a>'.encode()


class NbsRealestateTest(unittest.TestCase):
    def setUp(self):
        self.store = get_store(Settings(tushare_token="", db_sqlite_path=":memory:"))
        self.addCleanup(self.store.close)
        self.ctx = SyncContext(Mock(), self.store, Settings(tushare_token=""))
        self.dataset = DATASETS["cn_realestate"]
        self.pages = {
            nbs.ARCHIVE: index(OCT, 10),
            nbs.ARCHIVE + "index_1.html": index(SEP, 9),
            OCT: OCT_HTML, SEP: SEP_HTML, XLSX: OCT_XLSX,
        }
        self.fetch = Mock(side_effect=self.pages.__getitem__)
        self.fetch_patch = patch.object(nbs.NbsFetcher, "fetch", self.fetch)
        self.addCleanup(self.fetch_patch.stop)
        self.fetch_patch.start()

    def sync(self):
        return run_dataset(self.ctx, self.dataset, "20261001", "20261031", "history")

    def test_xlsx_primary_and_attachment_dedup(self):
        self.pages[OCT] = OCT_HTML.split(b"<table>")[0] + OCT_HTML.split(b"</table>")[1]
        self.assertEqual(self.sync(), (1, 1))
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list].count(XLSX), 1)
        fields = ", ".join(EXPECTED)
        self.assertEqual(self.store.query_one(f"SELECT {fields} FROM cn_realestate"), tuple(EXPECTED.values()))

    def test_missing_or_corrupt_xlsx_falls_back(self):
        for mode in ("unlisted", "404", "corrupt"):
            with self.subTest(mode=mode):
                self.pages[OCT] = OCT_HTML
                if mode == "unlisted":
                    self.pages[OCT] = OCT_HTML.split(b"</table>")[0] + b"</table>"
                elif mode == "404":
                    def fetch(url):
                        if url == XLSX:
                            raise HTTPError(url, 404, "missing", {}, None)
                        return self.pages[url]
                    self.fetch.side_effect = fetch
                else:
                    self.fetch.side_effect = self.pages.__getitem__
                    self.pages[XLSX] = b"bad zip"
                with self.assertLogs(nbs.logger, "INFO") as logs:
                    self.assertEqual(self.sync(), (1, 1))
                self.assertTrue(any("使用 HTML 表1" in line for line in logs.output))
                self.assertEqual(self.store.query_one(
                    "SELECT sales_area_ytd, sales_area_ytd_yoy, starts_area_ytd, starts_area_ytd_yoy FROM cn_realestate"
                ), (61358, -13.7, 37036, -24.4))

    def test_dual_failure_freezes_existing_row_and_new_install(self):
        good = nbs.fetch_report(self.fetch, OCT, "202610")
        self.pages[XLSX] = b"bad zip"
        self.pages[OCT] = OCT_HTML.replace("亿元".encode(), "万元".encode(), 1)
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    nbs.write_report(self.store, self.dataset, good)
                with self.assertLogs(nbs.logger, "WARNING") as logs:
                    with self.assertRaisesRegex(ValueError, "已有数据冻结"):
                        self.sync()
                self.assertTrue(any("冻结该期" in line for line in logs.output))
                self.assertEqual(self.store.query_one(
                    "SELECT status, affected_rows FROM sync_run ORDER BY id DESC"
                ), ("failed", 0))
                if existing:
                    self.assertEqual(self.store.query_one("SELECT * FROM cn_realestate"), (
                        "202610", "20261116", OCT, good["definition_version"], *EXPECTED.values(),
                    ))
                else:
                    self.assertFalse(self.store.column_types("cn_realestate"))

    def test_february_combined_report(self):
        self.pages[nbs.ARCHIVE] = index(FEB, 2)
        self.pages[FEB] = SEP_HTML.replace("1—9".encode(), "1—2".encode())
        self.assertEqual(run_dataset(self.ctx, self.dataset, "20260201", "20260228", "history"), (1, 1))
        self.assertEqual(self.store.query("SELECT month FROM cn_realestate"), [("202602",)])

    def test_units_and_period_validation(self):
        self.assertEqual(nbs.parse_xlsx(OCT_XLSX, "202610")[1], EXPECTED)
        self.assertEqual(nbs.number("－13.7％", yoy=True), -13.7)
        self.assertEqual(nbs.number(0), 0)
        with self.assertRaises(ValueError):
            nbs.number("21.6%")
        with self.assertRaisesRegex(ValueError, "报告期"):
            nbs.parse_xlsx(OCT_XLSX, "202609")
        with self.assertRaisesRegex(ValueError, "标题"):
            nbs.fetch_report(self.fetch, OCT, "202609")

    def test_repeated_upsert_and_null_preservation(self):
        self.sync()
        before = self.store.query("SELECT * FROM cn_realestate")
        self.sync()
        self.assertEqual(self.store.query("SELECT * FROM cn_realestate"), before)
        self.pages[OCT] = OCT_HTML.replace(b"61358", b"").split(b"</table>")[0] + b"</table>"
        self.sync()
        self.assertEqual(self.store.query("SELECT * FROM cn_realestate"), before)

    def test_cli_history_window_in_memory(self):
        pages = []
        def readback():
            pages.extend(self.store.query("SELECT month, sales_area_ytd FROM cn_realestate ORDER BY month"))
        with patch.object(cli, "build_context", return_value=self.ctx), patch.object(
            self.store, "close", side_effect=readback
        ):
            self.assertEqual(cli.main(["sync", "cn_realestate", "--history", "--start", "20260901", "--end",
                                       "20261031"]), 0)
        self.assertEqual(self.ctx.mode, "history")
        self.assertEqual(pages, [("202609", 56483.0), ("202610", 61358.0)])
        print("SQLite offline replay:", pages)

    def test_archive_paginates_past_old_footer_link(self):
        self.pages[nbs.ARCHIVE] += '<a href="./202302/t20230217_1.html">联系我们</a>'.encode()
        page_two = nbs.ARCHIVE + "index_1.html"

        self.assertEqual(
            run_dataset(self.ctx, self.dataset, "20260901", "20261031", "history"), (2, 2)
        )
        self.fetch.assert_any_call(page_two)
        self.assertEqual(
            self.store.query("SELECT month FROM cn_realestate ORDER BY month"),
            [("202609",), ("202610",)],
        )

    def test_daily_retries_known_gap_outside_window(self):
        self.pages[OCT] = OCT_HTML.split(b"<table>")[0]
        self.pages[XLSX] = b"bad zip"
        with self.assertLogs(nbs.logger, "WARNING"), self.assertRaises(ValueError):
            self.sync()
        self.pages[OCT] = OCT_HTML
        self.pages[XLSX] = OCT_XLSX
        with patch.object(nbs, "report_window", return_value={"202612"}), patch.object(
            nbs, "discover", return_value={}
        ):
            self.assertEqual(run_dataset(self.ctx, self.dataset, "20261201", "20261231", "daily"), (1, 1))

    def test_official_url_gate(self):
        self.fetch_patch.stop()
        with self.assertRaisesRegex(ValueError, "非统计局"):
            nbs.NbsFetcher().fetch("https://www.stats.gov.cn.example.invalid/data")


if __name__ == "__main__":
    unittest.main()
