"""Synthetic state transitions and frozen replay against an optional market fixture."""
from contextlib import closing
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    'mainline_monitor', str(Path(__file__).resolve().parents[1] / 'scripts/mainline_monitor.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def days(values):
    return {'2026-01-{:02d}'.format(i + 1): v for i, v in enumerate(values)}


class MainlineTest(unittest.TestCase):
    def test_priority_and_events(self):
        signals, _ = m.replay(days([{'x': 18000, 'y': 19000, '并购重组': 20000}]))
        self.assertEqual([(s['board'], s['kind']) for s in signals], [('x', 'FAST'), ('y', 'FAST')])

    def test_onlist_weakness_never_revokes(self):
        # V3: 身份与分数脱钩——在榜走弱不撤销、无冷却，FAST 只报一次
        _, snapshots = m.replay(days([{'x': 18000}] + [{'x': 9000}] * 6))
        self.assertEqual(snapshots['2026-01-07'][0][8], 'ACTIVE')
        signals, _ = m.replay(days([{'x': 18000}] + [{'x': 9000}] * 6))
        self.assertEqual([s['kind'] for s in signals if s['board'] == 'x'], ['FAST'])
        signals, _ = m.replay(days([{'x': 18000}] + [{'x': 20000}] * 10))
        self.assertEqual([s['kind'] for s in signals if s['board'] == 'x'], ['FAST'])

    def test_absence_exit_and_reconfirm(self):
        signals, snapshots = m.replay(days([{'x': 18000}] + [{}] * 4 + [{'x': 18000}]))
        # 缺席第 3 日(01-04) EXIT；01-06 回榜重新确认 → 两次 FAST
        self.assertEqual(len([s for s in signals if s['kind'] == 'FAST']), 2)
        self.assertEqual([r[2] for r in snapshots['2026-01-04'] if r[1] == 'x'], ['EXIT'])
        self.assertEqual(snapshots['2026-01-06'][0][8], 'ACTIVE')

    def test_peak_decline_stays_active_and_gap_resets(self):
        _, snapshots = m.replay(days([{'x': 18000}, {'x': 7000}]))
        self.assertEqual(snapshots['2026-01-02'][0][2], 'MAINLINE')
        self.assertEqual(snapshots['2026-01-02'][0][8], 'ACTIVE')
        # 在榜回落不退出；缺席 3 日即退出重置，回榜重新确认
        signals, _ = m.replay(days([{'x': 18000}] + [{}] * 5 + [{'x': 18000}]))
        self.assertEqual(len(signals), 2)
        signals, _ = m.replay(days([{'x': 18000}] + [{}] * 6 + [{'x': 18000}]))
        self.assertEqual(len(signals), 2)

    def test_b_strict_peak_and_prefix(self):
        values = [{'x': 5000 + i * 500} for i in range(12)]
        signals, snapshots = m.replay(days(values))
        self.assertEqual(signals[-1]['kind'], 'B')
        for n in range(1, len(values)):
            small_signals, small_snapshots = m.replay(days(values[:n]))
            self.assertEqual(small_signals, [s for s in signals if s['date'] <= list(days(values))[n-1]])
            self.assertEqual(small_snapshots, {k: snapshots[k] for k in small_snapshots})
        values[-1] = {'x': 6000}
        self.assertFalse(any(s['kind'] == 'B' for s in m.replay(days(values))[0]))

    def test_b_requires_10000(self):
        # V3: B 通道绝对门槛 1 万分（防商业航天 2026-10-29 7044 假确认事故）
        values = [{'x': 5000 + i * 450} for i in range(11)] + [{'x': 9900}]
        self.assertFalse(any(s['kind'] == 'B' for s in m.replay(days(values))[0]))
        values = [{'x': 5000 + i * 450} for i in range(11)] + [{'x': 10100}]
        self.assertTrue(any(s['kind'] == 'B' for s in m.replay(days(values))[0]))
        values = [{'x': 1000 + i * 100} for i in range(11)] + [{'x': 2100}]
        self.assertFalse(any(s['kind'] == 'B' for s in m.replay(days(values))[0]))

    def test_suspension_writes_no_row(self):
        # V3: 掉榜悬置日不写任何 x 行（页面熄灯），回归日恢复 ACTIVE 且天数延续
        _, snaps = m.replay(days([{'x': 18000}, {}, {}, {'x': 5000}]))
        for d in ('2026-01-02', '2026-01-03'):
            self.assertFalse([r for r in snaps[d] if r[1] == 'x'])
        active = [r for r in snaps['2026-01-04'] if r[1] == 'x' and r[2] == 'MAINLINE']
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0][8], 'ACTIVE')
        self.assertEqual(active[0][6], 4)   # days_in_role 含 2 个悬置日

    def test_return_within_two_misses_stays_mainline(self):
        vals = [{'x': 18000}, {}, {}, {'x': 5000}]
        signals, snaps = m.replay(days(vals))
        exit_rows = [r for rs in snaps.values() for r in rs if r[2] == 'EXIT']
        self.assertFalse(exit_rows)                          # 缺 2 日即回榜，不退出
        self.assertEqual([s['kind'] for s in signals], ['FAST'])  # 回归不重新确认

    def test_exit_after_three_missed_sessions(self):
        vals = [{'x': 18000}, {}, {}, {}, {'x': 5000}]
        signals, snaps = m.replay(days(vals))
        exit_rows = [r for rs in snaps.values() for r in rs if r[2] == 'EXIT']
        self.assertEqual(len(exit_rows), 1)
        self.assertEqual(exit_rows[0][0], '2026-01-04')      # 第 3 个缺席日
        self.assertEqual(exit_rows[0][3], 'FAST')            # 原信号类型
        later_active = [r for d, rs in snaps.items() for r in rs
                        if r[1] == 'x' and r[2] == 'MAINLINE' and r[8] == 'ACTIVE'
                        and d > '2026-01-04']
        self.assertFalse(later_active)                       # 退出后不得再报 ACTIVE

    def test_threshold_boundaries(self):
        # codex 审计补充（0189e85 审计🟡）：确认三通道的边界值回归保险（PREP 信号不计入）
        conf = lambda sigs: [s['kind'] for s in sigs if s['kind'] != 'PREP']
        # FAST 16999/17000
        self.assertEqual(conf(m.replay(days([{'x': 16999}]))[0]), [])
        self.assertEqual(conf(m.replay(days([{'x': 17000}]))[0]), ['FAST'])
        # A 11999/12000 且近10在榜 2/3 天
        self.assertEqual(conf(m.replay(days([{'x': 11999}] * 3))[0]), [])
        self.assertEqual(conf(m.replay(days([{'x': 12000}] * 3))[0]), ['A'])
        self.assertEqual(conf(m.replay(days([{'x': 12000}, {}, {'x': 12000}]))[0]), [])
        # B 9999/10000（段龄≥11、近10在榜≥4、严格新高齐备）
        ramp = [{'x': 5000 + i * 450} for i in range(11)]
        self.assertEqual(conf(m.replay(days(ramp + [{'x': 9999}]))[0]), [])
        self.assertEqual(conf(m.replay(days(ramp + [{'x': 10000}]))[0]), ['B'])
        # 段龄 10/11：总第 11 个在榜日（seg_len=10）即使 1 万+新高也不确认
        self.assertEqual(conf(m.replay(days(ramp[:10] + [{'x': 10000}]))[0]), [])
        self.assertEqual(conf(m.replay(days(ramp[:10] + [{'x': 10000}, {'x': 10500}]))[0]), ['B'])
        # 严格新高：等于此前峰值不确认（此前峰值已≥1万分，排除门槛干扰）
        strict = [{'x': 5000 + i * 500} for i in range(11)]   # 峰值 10000
        self.assertEqual(conf(m.replay(days(strict + [{'x': 10000}]))[0]), [])
        self.assertEqual(conf(m.replay(days(strict + [{'x': 10500}]))[0]), ['B'])

    def test_suspension_chain_and_exit_row_fields(self):
        # codex 审计补充：缺2回缺2回缺3，只在最后第 3 缺席日 EXIT 且整行字段正确
        vals = [{'x': 18000}, {}, {}, {'x': 18000}, {}, {}, {'x': 18000}, {}, {}, {}]
        signals, snaps = m.replay(days(vals))
        self.assertEqual([s['kind'] for s in signals if s['board'] == 'x'], ['FAST'])  # 回归两次均不重新确认
        exits = [r for rs in snaps.values() for r in rs if r[2] == 'EXIT']
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0][0], '2026-01-10')   # 第 3 个连续缺席日
        self.assertEqual((exits[0][3], exits[0][4], exits[0][5], exits[0][6], exits[0][7], exits[0][8]),
                         ('FAST', '2026-01-01', 18000.0, 10, 18000.0, 'EXITED'))
        for d in ('2026-01-02', '2026-01-03', '2026-01-05', '2026-01-06', '2026-01-08', '2026-01-09'):
            self.assertFalse([r for r in snaps[d] if r[1] == 'x'])   # 悬置日不亮灯

    def test_prep_resets_after_absence(self):
        signals, snaps = m.replay(days([{'x': 5000}, {'x': 5000}, {}, {'x': 5000}]))
        preps = [r for rs in snaps.values() for r in rs if r[2] == 'PREP']
        self.assertEqual([(r[0], r[6]) for r in preps], [('2026-01-02', 1), ('2026-01-04', 1)])  # 掉榜日预备天数清零

    def test_onlist_zero_or_negative_stays_active(self):
        _, snaps = m.replay(days([{'x': 18000}] + [{'x': 0}] * 3 + [{'x': -500}]))
        for d in ('2026-01-02', '2026-01-03', '2026-01-04', '2026-01-05'):
            active = [r for r in snaps[d] if r[1] == 'x' and r[2] == 'MAINLINE']
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0][8], 'ACTIVE')   # 在榜（哪怕零分负分）身份不灭

    def test_frozen_ordered_signals(self):
        import json
        import sqlite3
        fixture = m.DB.resolve()
        if not fixture.exists() or fixture.stat().st_size == 0:
            self.skipTest("缺少冻结回放 fixture：board_strength.db 不存在或为 0 字节")
        with closing(sqlite3.connect(fixture.as_uri() + "?mode=ro", uri=True)) as con:
            has_table = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='board_strength'"
            ).fetchone()
            self.assertIsNotNone(
                has_table, "冻结回放 fixture 非空，但 board_strength.db 缺少 board_strength 表"
            )
            actual, _ = m.replay(m.load_days(con))

        reference_spec = importlib.util.spec_from_file_location(
            'mainline_reference', str(Path(__file__).with_name('mainline_reference_impl.py')))
        reference = importlib.util.module_from_spec(reference_spec)
        reference_spec.loader.exec_module(reference)
        reference.BS = str(m.DB)
        self.assertEqual(m.EVENTS, reference.EVENT)
        self.assertEqual(actual, reference.run_reference())
        with open(str(m.DB.with_name('mainline_signals_reference.json')), encoding='utf-8') as f:
            self.assertEqual(actual, json.load(f)['signals'])


if __name__ == '__main__':
    unittest.main()
