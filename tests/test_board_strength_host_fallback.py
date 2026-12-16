#!/usr/bin/env python3
"""板块强度 L1 域名回退回归测试（不联网、不触碰生产数据）。

防的是 2026-12-15/16 两次事故：短线侠 live 接口先 .cn 全站 403（改 .com 恢复），
次日主域 /api 也 403（api.duanxianxia.com 才正常）。脚本不能再把域名写死成单值。
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.board_strength_db as b  # noqa: E402


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


PLATES = {"1": {"code": "801159", "name": "机器人", "val": 7608, "ztcount": 16},
          "2": {"code": "803029", "name": "物理AI", "val": 2645, "ztcount": 5}}


class HostFallbackTests(unittest.TestCase):
    def test_api_subdomain_is_first_candidate(self):
        self.assertEqual(b.API_HOSTS[0], 'https://api.duanxianxia.com')
        self.assertIn('https://duanxianxia.com', b.API_HOSTS)
        self.assertIn('https://duanxianxia.cn', b.API_HOSTS)

    def test_live_headers_use_primary_site(self):
        h = b._h_live()
        self.assertEqual(h['Origin'], 'https://duanxianxia.com')
        self.assertEqual(h['Referer'], 'https://duanxianxia.com/web/qxlive')

    def test_fetch_live_falls_back_on_403(self):
        calls = []

        def fake_post(url, data, headers, timeout=25, tries=4):
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError(f'{url} 请求失败: 403')
            return FakeResp({'plates': PLATES})

        with patch.object(b, '_post', side_effect=fake_post):
            out = b.fetch_live()
        self.assertEqual(calls[0], 'https://api.duanxianxia.com/api/getLiveByStrong')
        self.assertEqual(calls[1], 'https://duanxianxia.com/api/getLiveByStrong')
        self.assertEqual(out, [('801159', '机器人', 7608, 16), ('803029', '物理AI', 2645, 5)])

    def test_fetch_live_all_hosts_fail_mentions_every_host(self):
        with patch.object(b, '_post', side_effect=RuntimeError('403')):
            with self.assertRaises(RuntimeError) as ctx:
                b.fetch_live()
        msg = str(ctx.exception)
        for host in b.API_HOSTS:
            self.assertIn(host, msg)


if __name__ == '__main__':
    unittest.main()
