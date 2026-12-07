"""交易日历读写回归测试，仅使用临时 SQLite 和模拟数据源。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import read_trade_dates
from app.providers import FallbackProvider, FallbackResult
from app.storage import SqliteStore
from app.sync.base import Dataset, SyncContext, _normalize_trade_cal_frame, sync_trade_cal
from app.tushare_client import TushareClient


class TradeCalTests(unittest.TestCase):
    def setUp(self):
        self.store = SqliteStore(":memory:")
        self.addCleanup(self.store.close)
        self.store.execute("""
            CREATE TABLE trade_cal (
                exchange TEXT, cal_date TEXT, is_open INTEGER,
                UNIQUE (exchange, cal_date)
            )
        """)

    def test_read_returns_unique_sse_open_days_in_order(self):
        self.store.execute("""
            INSERT INTO trade_cal VALUES
                ('SSE', '20261207', 1),
                (NULL, '20261207', 1),
                ('SZSE', '20261207', 1),
                ('SZSE', '20261203', 1),
                (NULL, '20261202', 1),
                ('SSE', '20261206', 0),
                ('SSE', '20261204', 1),
                ('SSE', '20261201', 1)
        """)
        self.assertEqual(
            read_trade_dates(self.store, "20261202", "20261207"),
            ["20261204", "20261207"],
        )

    def test_normalize_exchange(self):
        for fields in ({"exchange": None}, {"exchange": ""}, {}, {"exchange": "SZSE"}):
            with self.subTest(fields=fields):
                frame = pd.DataFrame([{"cal_date": "20261207", **fields}])
                self.assertEqual(
                    _normalize_trade_cal_frame(frame).to_dict("records"),
                    [{"cal_date": "20261207", "exchange": "SSE"}],
                )

    def test_normalize_empty_frame(self):
        frame = _normalize_trade_cal_frame(pd.DataFrame())
        self.assertTrue(frame.empty)
        self.assertIn("exchange", frame.columns)

    def test_sync_normalizes_tushare_and_fallback_before_upsert(self):
        dataset = Dataset("trade_cal", "trade_cal", "trade_cal", ("exchange", "cal_date"), "trade_cal")
        date = "20261207"
        frame = pd.DataFrame([{"cal_date": date, "is_open": 1}])
        for reason in (None, "timeout", "tushare_empty"):
            with self.subTest(reason=reason):
                self.store.execute("DELETE FROM trade_cal")
                client = Mock(spec=TushareClient)
                provider = Mock(spec=FallbackProvider)
                provider.fetch_trade_cal.return_value = FallbackResult(frame, "test", reason)
                if reason == "timeout":
                    client.query.side_effect = RuntimeError(reason)
                else:
                    client.query.return_value = frame if reason is None else pd.DataFrame()
                settings = Mock(sync_batch_size=5000)
                ctx = SyncContext(client, self.store, settings, fallback_provider=provider)

                self.assertEqual(sync_trade_cal(ctx, dataset, date, date, None), (1, 1))
                self.assertEqual(self.store.query("SELECT exchange FROM trade_cal"), [("SSE",)])
                if reason is None:
                    provider.fetch_trade_cal.assert_not_called()
                else:
                    provider.fetch_trade_cal.assert_called_once_with(date, date, reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
