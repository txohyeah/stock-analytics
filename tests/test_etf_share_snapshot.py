"""ETF 份额日期与同日收盘回归测试，仅使用内存库和模拟行情。"""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.analytics.etf_sentinel import _share
from scripts import etf_share_snapshot as snapshot


class EtfShareSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.executescript("""
            CREATE TABLE trade_cal(cal_date TEXT, is_open INTEGER);
            INSERT INTO trade_cal VALUES ('20261202', 1), ('20261203', 0), ('20261204', 1);
            CREATE TABLE fund_daily(ts_code TEXT, trade_date TEXT, close REAL);
            INSERT INTO fund_daily VALUES
                ('510300.SH', '20261202', 4.151), ('510300.SH', '20261204', 4.129),
                ('510500.SH', '20261204', 6.639);
        """)
        today = patch.object(snapshot, "today_yyyymmdd", return_value="20261204")
        self.today = today.start()
        self.addCleanup(today.stop)

    def test_previous_open_day_close_and_repeat(self):
        quotes = {"510300.SH": 55e9, "510500.SH": 14e9}
        with patch.object(snapshot, "_fetch_tencent_quotes", return_value=quotes):
            self.assertEqual(snapshot.snapshot_today(self.con), quotes)
            self.con.execute("UPDATE etf_share_daily SET close=9")
            snapshot.snapshot_today(self.con)
        self.assertEqual(self.con.execute(
            "SELECT ts_code, trade_date, close FROM etf_share_daily ORDER BY ts_code"
        ).fetchall(), [("510300.SH", "20261202", 4.151), ("510500.SH", "20261202", None)])

    def test_known_closed_day_skips_without_network(self):
        self.today.return_value = "20261203"
        with patch.object(snapshot, "is_trade_day_today") as calendar, \
                patch.object(snapshot, "_fetch_tencent_quotes") as fetch:
            self.assertIsNone(snapshot.snapshot_today(self.con))
        calendar.assert_not_called()
        fetch.assert_not_called()

    def test_calendar_error_is_not_skipped(self):
        self.today.return_value = "20261205"
        with patch.object(snapshot, "is_trade_day_today", return_value=None), \
                patch.object(snapshot, "_fetch_tencent_quotes") as fetch:
            with self.assertRaisesRegex(RuntimeError, "无法确定"):
                snapshot.snapshot_today(self.con)
        fetch.assert_not_called()

    def test_share_capture_without_daily_prices(self):
        self.con.execute("DROP TABLE fund_daily")
        with patch.object(snapshot, "_fetch_tencent_quotes", return_value={"510300.SH": 55e9}):
            snapshot.snapshot_today(self.con)
        self.assertIsNone(self.con.execute("SELECT close FROM etf_share_daily").fetchone()[0])

    def test_parse_positive_share_fields_only(self):
        fields = [""] * 77
        fields[2], fields[3], fields[72], fields[73] = "510300", "4.129", "-1", "55624087700"
        with patch.object(snapshot.requests, "get") as get:
            get.return_value.content = ('v_sh510300="' + "~".join(fields) + '";').encode("gbk")
            self.assertEqual(snapshot._fetch_tencent_quotes(snapshot.ETF_SENTINEL_CODES),
                             {"510300.SH": 55624087700})

    def test_share_text_reports_interval_and_excludes_future(self):
        self.con.executescript("""
            CREATE TABLE etf_share_daily(ts_code TEXT, trade_date TEXT, shares REAL);
            INSERT INTO etf_share_daily VALUES
                ('510300.SH', '20261127', 1e8), ('510300.SH', '20261202', 1.02e8),
                ('510300.SH', '20261204', 2e8);
        """)
        change, message, shares = _share(self.con, "510300.SH", "20261203")
        self.assertAlmostEqual(change, 0.02)
        self.assertIn("截至 20261202（较 20261127）", message)
        self.assertEqual(shares, 1.02)


if __name__ == "__main__":
    unittest.main()
