#!/usr/bin/env python3
"""Offline tests for the NBS 70-city housing price sync."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import cli
from app.config import Settings
from app.db import get_store
from app.sync import nbs
from app.sync.base import SyncContext, run_dataset
from app.sync.registry import DATASETS, MACRO_MONTHLY_ORDER

OCT = nbs.ARCHIVE + "202611/t20261116_1965836.html"
JAN = nbs.ARCHIVE + "202602/t20260213_1962617.html"
TITLE = "70个大中城市商品住宅销售价格变动情况"
FIXTURE = Path(__file__).with_name("fixtures") / "nbs-house-price-202610.html"
HTML = FIXTURE.read_text(encoding="utf-8")
BEIJING = ("北京", 97.4, 99.9, 98.5, 100.0)


def index(url, period):
    return f'<a href="{url}">{period}月份{TITLE}</a>'.encode()


class NbsHousePriceTest(unittest.TestCase):
    def setUp(self):
        settings = Settings(tushare_token="", db_sqlite_path=":memory:")
        self.store = get_store(settings)
        self.addCleanup(self.store.close)
        self.ctx = SyncContext(Mock(), self.store, settings)
        self.dataset = DATASETS["cn_house_price"]
        self.pages = {nbs.ARCHIVE: index(OCT, "2026年10"), OCT: HTML.encode()}
        fetch = patch.object(nbs.NbsFetcher, "fetch", side_effect=self.pages.__getitem__)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    def sync(self):
        return run_dataset(self.ctx, self.dataset, "20261001", "20261031", "history")

    def snapshot(self):
        return self.store.query("SELECT * FROM cn_house_price ORDER BY month, city")

    def test_cli_writes_70_cities_and_beijing_indices(self):
        with patch.object(cli, "build_context", return_value=self.ctx), patch.object(
            self.store, "close"
        ), patch.object(cli, "send_text") as notify:
            status = cli.main(["sync", "cn_house_price", "--history", "--start", "20261001", "--end", "20261031"])
        self.assertEqual(status, 0)
        notify.assert_not_called()
        self.assertIn("cn_house_price", MACRO_MONTHLY_ORDER)
        self.assertEqual(self.store.query_one(
            "SELECT COUNT(*), COUNT(DISTINCT city) FROM cn_house_price WHERE month = '202610'"
        ), (70, 70))
        self.assertEqual(self.store.query_one(
            "SELECT city, new_yoy_index, new_mom_index, used_yoy_index, used_mom_index "
            "FROM cn_house_price WHERE month = '202610' AND city = '北京'"
        ), BEIJING)
        self.assertEqual(self.store.query_one("SELECT DISTINCT definition_version FROM cn_house_price"),
                         ("nbs-70city-v2",))

    def test_conflicting_duplicate_freezes_existing_period(self):
        self.sync()
        before = self.snapshot()
        # Even a disagreement in the published average must freeze the period.
        first, separator, repeated = HTML.rpartition("<p>表1：")
        self.assertIn("<td>97.7</td>", repeated)
        self.pages[OCT] = (first + separator + repeated.replace("<td>97.7</td>", "<td>97.6</td>", 1)).encode()
        with self.assertLogs(nbs.logger, "WARNING"), self.assertRaisesRegex(ValueError, "重复表数值不一致"):
            self.sync()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.query_one(
            "SELECT status, affected_rows FROM sync_run ORDER BY id DESC"
        ), ("failed", 0))

    def test_69_cities_rejects_entire_period(self):
        partial, replacements = re.subn(r"<td>唐　　山</td>(<td>[^<]*</td>){3}", "<td></td>" * 4, HTML, count=1)
        self.assertEqual(replacements, 1)
        self.pages[OCT] = partial.encode()
        with self.assertLogs(nbs.logger, "WARNING"), self.assertRaisesRegex(ValueError, "69 城"):
            self.sync()
        self.assertFalse(self.store.column_types("cn_house_price"))

    def test_duplicate_city_rejects_entire_period(self):
        self.pages[OCT] = HTML.replace("<td>唐　　山</td>", "<td>北 京</td>", 1).encode()
        with self.assertLogs(nbs.logger, "WARNING"), self.assertRaisesRegex(ValueError, "重复: 北京"):
            self.sync()
        self.assertFalse(self.store.column_types("cn_house_price"))

    def test_area_segment_tables_are_ignored(self):
        page = nbs.ReleasePage(HTML.encode())
        self.assertEqual(len(page.tables), 12)
        with patch.object(nbs, "expand_table", wraps=nbs.expand_table) as expand:
            prices = nbs.parse_house_price(page, "202610")
        self.assertEqual([call.args[0] for call in expand.call_args_list],
                         [page.tables[i] for i in (0, 1, 6, 7)])
        self.assertIn(BEIJING, prices)
        self.assertIn("秦皇岛", {row[0] for row in prices})

    def test_january_title_and_six_column_tables_are_supported(self):
        # January publishes only city, MoM and YoY on each side.
        first_two = HTML.split("<p>表3：", 1)[0].replace("2026年10月", "2026年1月")
        january = re.sub(
            r"<th>1-10月平均</th>|<th>上年同期\s*=\s*100</th>", "", first_two
        )
        def drop_averages(match):
            cells = re.findall(r"<td>[^<]*</td>", match[0])
            return "<tr>" + "".join(cell for i, cell in enumerate(cells) if i not in (3, 7)) + "</tr>"

        january = re.sub(r"<tr><td>.*?</tr>", drop_averages, january)
        self.pages[nbs.ARCHIVE] = index(JAN, "2026年1")
        self.pages[JAN] = january.encode()
        self.assertEqual(run_dataset(self.ctx, self.dataset, "20260101", "20260131", "history"), (70, 70))
        self.assertEqual(self.store.query_one("SELECT month, COUNT(*) FROM cn_house_price GROUP BY month"),
                         ("202601", 70))

    def test_daily_replay_leaves_snapshot_hash_unchanged(self):
        self.sync()
        before = sha256(repr(self.snapshot()).encode()).hexdigest()
        self.pages[nbs.ARCHIVE] += (
            '<a href="./202609/t20260901_1.html">2026年统计数据</a>'.encode()
        )
        self.pages[nbs.ARCHIVE + "index_1.html"] = (
            '<a href="./202608/t20260831_1.html">2026年统计数据</a>'.encode()
        )
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 11, 19, tzinfo=nbs.BEIJING)
        with patch.object(nbs, "datetime", clock):
            self.assertEqual(run_dataset(self.ctx, self.dataset, "20261119", "20261119", "daily"), (70, 70))
        self.assertEqual(sha256(repr(self.snapshot()).encode()).hexdigest(), before)
        self.assertEqual(self.store.query("SELECT * FROM cn_house_price_pending"), [])


if __name__ == "__main__":
    unittest.main()
