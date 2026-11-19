#!/usr/bin/env python3
"""PMI 白名单、落表列序和同月空值合并的离线回归测试。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.storage import SqliteStore
from app.sync.base import SyncContext, sync_single_call
from app.sync.registry import DATASETS
from app.tushare_client import TushareClient


PMI_COLUMNS = (
    "month", "pmi010000", "pmi010400", "pmi010500", "pmi010600", "pmi010700",
    "pmi010800", "pmi011400", "pmi020100", "pmi020200", "pmi030000",
)


class MacroPmiTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.store = SqliteStore(str(Path(temp_dir.name) / "stock.db"))
        self.addCleanup(self.store.close)
        self.frame = pd.DataFrame([{
            "unrequested": 99.9,
            "month": "202610",
            **dict.fromkeys(PMI_COLUMNS[1:], 50.0),
        }])
        # 模拟 Tushare 按 fields 白名单返回 DataFrame。
        self.client = Mock(spec=TushareClient)
        self.client.query.side_effect = lambda api_name, fields: self.frame.loc[:, fields.split(",")]
        self.ctx = SyncContext(self.client, self.store, Settings(tushare_token=""))

    def sync_pmi(self):
        return sync_single_call(self.ctx, DATASETS["cn_pmi"], "20050101", "20261031", None)

    def test_requests_only_fields_without_date_parameters(self):
        self.sync_pmi()
        self.client.query.assert_called_once_with("cn_pmi", fields=",".join(PMI_COLUMNS))

    def test_stores_projected_dataframe_columns_in_order(self):
        self.sync_pmi()
        columns = self.store.query('PRAGMA table_info("cn_pmi")')
        self.assertEqual(tuple(column[1] for column in columns), PMI_COLUMNS)
        self.assertEqual(self.store.query("SELECT typeof(month), typeof(pmi010000) FROM cn_pmi"),
                         [("text", "real")])

    def test_same_month_null_does_not_overwrite_non_null(self):
        self.frame.loc[0, ["pmi010500", "pmi011400"]] = [51.2, 48.6]
        self.sync_pmi()
        self.frame.loc[0, ["pmi010500", "pmi011400", "pmi010000"]] = [float("nan"), None, 50.4]
        self.sync_pmi()
        rows = self.store.query(
            'SELECT month, pmi010000, pmi010500, pmi011400 FROM "cn_pmi" ORDER BY month'
        )
        self.assertEqual(rows, [("202610", 50.4, 51.2, 48.6)])


if __name__ == "__main__":
    unittest.main()
