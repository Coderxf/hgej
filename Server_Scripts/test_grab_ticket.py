"""
test_grab_ticket.py - 抢票核心逻辑单元测试（unittest，零外部依赖）

覆盖 11-21 事故（毫秒/秒梯度混用导致 sleep(300) 卡死整场）、11-25 事故
（job() 运行时缺 import 崩掉整场）、12-06 事故（档位被青龙并发上限排队 /
校验耗时拖过点）及各关键纯函数的边界行为。部署前必跑：
  python3 -m unittest test_grab_ticket -v
"""

import base64
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import grab_ticket
import hz_common
from Cryptodome.Hash import SHA256
from Cryptodome.Signature import pkcs1_15


class NextWaitMsTest(unittest.TestCase):
    """卡点等待梯度：毫秒判定必须配毫秒休眠（11-21 事故回归）"""

    def test_far_future_sleeps_5min(self):
        self.assertEqual(grab_ticket.next_wait_ms(40 * 3600_000), 300_000)

    def test_over_1hour(self):
        self.assertEqual(grab_ticket.next_wait_ms(3_600_001), 300_000)

    def test_exactly_1hour_boundary(self):
        # 3600_000 恰在下一档（60s）
        self.assertEqual(grab_ticket.next_wait_ms(3_600_000), 60_000)

    def test_10_minutes(self):
        self.assertEqual(grab_ticket.next_wait_ms(600_001), 60_000)
        self.assertEqual(grab_ticket.next_wait_ms(600_000), 30_000)

    def test_1_minute(self):
        self.assertEqual(grab_ticket.next_wait_ms(60_001), 30_000)
        self.assertEqual(grab_ticket.next_wait_ms(60_000), 500)

    def test_regression_25_seconds_must_not_sleep_300(self):
        # 11-21 事故回归：启动提前 15s → diff=25000ms，绝不允许睡 300s
        self.assertEqual(grab_ticket.next_wait_ms(25_000), 500)

    def test_2s_boundary(self):
        self.assertEqual(grab_ticket.next_wait_ms(2_001), 500)
        self.assertEqual(grab_ticket.next_wait_ms(2_000), 10)

    def test_final_millisecond_scan(self):
        self.assertEqual(grab_ticket.next_wait_ms(1), 10)
        self.assertEqual(grab_ticket.next_wait_ms(0), 10)
        self.assertEqual(grab_ticket.next_wait_ms(-5_000), 10)   # 已过点立即返

    def test_monotonic_decrease_never_increases_sleep(self):
        # 从远到近，休眠值必须单调不增
        prev = 10**9
        for diff in [40 * 3600_000, 3_600_001, 3_600_000, 600_001, 600_000,
                     60_001, 60_000, 2_001, 2_000, 1_000, 100, 0, -1_000]:
            cur = grab_ticket.next_wait_ms(diff)
            self.assertLessEqual(cur, prev, f"梯度回涨: diff={diff}")
            prev = cur


class GetNextRunTimeTest(unittest.TestCase):
    """档位选择：7:00 / 11:30 / 17:00 / 跨天"""

    def test_before_7am(self):
        now = datetime(2026, 11, 21, 6, 0, 0)
        self.assertEqual(grab_ticket.get_next_run_time(now), datetime(2026, 11, 21, 7, 0, 0))

    def test_between_7_and_1130(self):
        now = datetime(2026, 11, 21, 7, 30, 0)
        self.assertEqual(grab_ticket.get_next_run_time(now), datetime(2026, 11, 21, 11, 30, 0))

    def test_between_1130_and_17(self):
        now = datetime(2026, 11, 21, 12, 0, 0)
        self.assertEqual(grab_ticket.get_next_run_time(now), datetime(2026, 11, 21, 17, 0, 0))

    def test_after_17_rolls_to_tomorrow(self):
        now = datetime(2026, 11, 21, 17, 30, 0)
        self.assertEqual(grab_ticket.get_next_run_time(now), datetime(2026, 11, 22, 7, 0, 0))

    def test_exactly_on_boundary_skips_to_next(self):
        # 恰好 07:00:00 整 → 已到点，跳下一档
        now = datetime(2026, 11, 21, 7, 0, 0)
        self.assertEqual(grab_ticket.get_next_run_time(now), datetime(2026, 11, 21, 11, 30, 0))


class ExtractAnchorOffsetsTest(unittest.TestCase):
    """秒跳变扫描：锚点提取 + 跨秒异常剔除"""

    def _mk_results(self, jump_offsets):
        """按锚点偏移序列合成扫描样本（每秒界推进 1000ms）"""
        results = []
        t = 1_000_000   # 本地 epoch 毫秒（合成基准，任意）
        sec = 1_800_000_000   # 对应合成 Date 秒
        results.append((t, sec))
        for _ in jump_offsets:
            t += 1000
            sec += 1
            results.append((t, sec))
            results.append((t + 40, sec))   # 稳定段采样
        return results

    def test_three_clean_anchors(self):
        results = self._mk_results([0, 0, 0])   # 三锚点同相位
        offsets, lines = grab_ticket.extract_anchor_offsets(results)
        self.assertEqual(len(offsets), 3)
        # 中点估计存在 ±量化差（稳定段采样偏移），极差应远小于秒界
        self.assertLessEqual(max(offsets) - min(offsets), 100)
        self.assertTrue(any("捕获跳变 3 次" in l for l in lines))

    def test_outlier_span_removed(self):
        # 第二个跳变间隔 2000ms（跨了两个秒界）→ 剔除
        results = []
        t, sec = 1_000_000, 1_800_000_000
        results.append((t, sec))
        t += 1000; sec += 1
        results.append((t, sec)); results.append((t + 40, sec))
        t += 2000; sec += 2                              # 异常：跨 2 秒
        results.append((t, sec)); results.append((t + 40, sec))
        t += 1000; sec += 1
        results.append((t, sec)); results.append((t + 40, sec))
        offsets, lines = grab_ticket.extract_anchor_offsets(results)
        self.assertEqual(len(offsets), 2)                # 首锚 + 尾锚
        self.assertTrue(any("异常" in l for l in lines))

    def test_no_jumps_returns_empty(self):
        results = [(1_000_000 + i * 50, 1_800_000_000) for i in range(10)]  # 同一秒
        offsets, _ = grab_ticket.extract_anchor_offsets(results)
        self.assertEqual(offsets, [])


class JobDepsTest(unittest.TestCase):
    """回归：job() 运行时依赖必须模块级可用。

    2026-11-25 事故：job() 使用 itertools/ThreadPoolExecutor 但模块级
    import 缺失，py_compile/unittest 均不报错，直到真实场次运行时
    NameError 崩掉整场（07:00/11:30 三场全废）。
    """

    def test_job_runtime_deps_importable(self):
        self.assertTrue(hasattr(grab_ticket, "itertools"), "缺少模块级 import itertools")
        self.assertTrue(hasattr(grab_ticket, "ThreadPoolExecutor"), "缺少 ThreadPoolExecutor 导入")

    def test_job_smoke_with_mocks(self):
        """job() 冒烟：mock 掉网络与等待，完整跑一遍 3 发不抛 NameError"""
        with patch.object(grab_ticket, "exchange_with_retry",
                          side_effect=[({"msg": "兑换成功"}, None)] * 3), \
             patch.object(grab_ticket, "report_result") as report, \
             patch.object(grab_ticket.time, "sleep"):
            grab_ticket.job(None, 0.0)   # NameError（itertools 等）会在此暴露
        self.assertEqual(report.call_count, 1)
        self.assertEqual(len(report.call_args[0][1]), 3)   # 3 发都进了统计

    def test_worker_exception_does_not_kill_job(self):
        """单发抛意外异常：不能带走整场的统计与结果确认（11-25 NameError 事故同类）"""
        boom = RuntimeError("boom")
        with patch.object(grab_ticket, "exchange_with_retry", side_effect=boom), \
             patch.object(grab_ticket, "report_result") as report, \
             patch.object(grab_ticket, "log_print") as log, \
             patch.object(grab_ticket.time, "sleep"):
            grab_ticket.job(None, 0.0)
        self.assertEqual(report.call_count, 1)
        self.assertTrue(any("本发异常: RuntimeError" in str(c) for c in log.call_args_list))


class WarmConnectionsTest(unittest.TestCase):
    """多连接预热：齐发每一发一条连接"""

    def test_opens_one_connection_per_shot(self):
        calls = []

        def _get(url, **kw):
            calls.append(url)
            return object()

        with patch.object(grab_ticket.session, "get", side_effect=_get):
            ok, cost_ms = grab_ticket.warm_connections(5)
        self.assertEqual((ok, len(calls)), (5, 5))
        self.assertGreaterEqual(cost_ms, 0)

    def test_partial_failure_reported(self):
        n = {"i": 0}

        def _get(url, **kw):
            n["i"] += 1
            if n["i"] in (2, 4):
                raise OSError("closed")
            return object()

        with patch.object(grab_ticket.session, "get", side_effect=_get):
            ok, _ = grab_ticket.warm_connections(4)
        self.assertEqual(ok, 2)

    def test_single_does_not_spawn_pool(self):
        with patch.object(grab_ticket.session, "get", return_value=object()) as get:
            self.assertEqual(grab_ticket.warm_connections(1)[0], 1)
        self.assertEqual(get.call_count, 1)


class WaitUntilTargetTest(unittest.TestCase):
    """卡点等待：预热必须发生在临近整点（距目标 ≤5s），不能一启动就预热

    服务器 keep-alive 空闲 15~20 秒即断。旧逻辑在 while 里写的是 diff>5000 才
    预热，等于任务一启动（提前 25~35 秒）就预热，到整点连接早已失效。
    """

    T0 = datetime(2026, 12, 10, 7, 0)

    def _run(self, start_ahead_ms, lead=80):
        clock = {"t": self.T0.timestamp() - start_ahead_ms / 1000}
        warmed_at = []

        def fake_warm(n):
            warmed_at.append(round((self.T0.timestamp() - clock["t"]) * 1000))
            return n, 68.0

        with patch.object(grab_ticket.time, "time", side_effect=lambda: clock["t"]), \
             patch.object(grab_ticket.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)), \
             patch.object(grab_ticket, "warm_connections", side_effect=fake_warm) as warm, \
             patch.object(grab_ticket, "log_print"):
            ok, got_lead = grab_ticket.wait_until_target(self.T0, 0.0, lead, warm_n=5)
        return ok, got_lead, warm.call_count, warmed_at

    def test_started_25s_early_warms_only_near_target(self):
        ok, lead, calls, at = self._run(25_000)
        self.assertTrue(ok)
        self.assertEqual((calls, len(at)), (1, 1))
        self.assertGreater(at[0], 2000)       # 不在最后 2 秒的细等阶段
        self.assertLessEqual(at[0], 5000)     # 距整点 5 秒才预热，连接到整点仍活着

    def test_started_inside_window_warms_immediately(self):
        _, _, calls, at = self._run(3_000)
        self.assertEqual(calls, 1)
        self.assertAlmostEqual(at[0], 3000, delta=1)

    def test_warm_uses_all_requested_timeout_budget_then_fires(self):
        """预热被拖满 3 秒超时：仍然赶在整点前回到等待，不会错过发射"""
        clock = {"t": self.T0.timestamp() - 5}
        with patch.object(grab_ticket.time, "time", side_effect=lambda: clock["t"]), \
             patch.object(grab_ticket.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)), \
             patch.object(grab_ticket, "warm_connections", side_effect=lambda n: (clock.__setitem__("t", clock["t"] + 3), (0, 3000.0))[1]), \
             patch.object(grab_ticket, "log_print") as log:
            ok, lead = grab_ticket.wait_until_target(self.T0, 0.0, 80, warm_n=5)
        self.assertTrue(ok)
        self.assertEqual(lead, 0)             # 在整点前 80ms 返回
        self.assertTrue(any("连接预热失败" in str(c) for c in log.call_args_list))

    def test_fires_at_requested_lead(self):
        _, lead, calls, at = self._run(100)   # 启动时只剩 100ms
        self.assertEqual(calls, 1)
        self.assertGreaterEqual(at[0], 80)


class ShouldFollowAfterTest(unittest.TestCase):
    """带时刻的跟随判定：「未开始」任何时刻都跟；「重复提交/兑换中」只在开局 3 秒内跟"""

    def test_not_started_follows_at_any_time(self):
        for t in (0.1, 2.0, 16.0, 59.0):
            self.assertTrue(grab_ticket.should_follow_after("活动还未开始！", t))

    def test_dup_follows_only_within_window(self):
        self.assertTrue(grab_ticket.should_follow_after("请勿重复提交", 0.3))
        self.assertTrue(grab_ticket.should_follow_after("正在兑换中，请稍后查看卡券状态", 2.9))
        # 12-09 早场实录：响应 T0+16~20s 才回，重发全部落空
        self.assertFalse(grab_ticket.should_follow_after("请勿重复提交", 16.5))
        self.assertFalse(grab_ticket.should_follow_after("正在兑换中，请稍后查看卡券状态", 19.9))

    def test_terminal_results_never_follow(self):
        for msg in ("手慢啦，优惠券被抢光了", "兑换成功", "本轮已抢完",
                    "对不起，您的积分不足", "实名用户每天最多兑换1次绿色出行抵扣券", ""):
            self.assertFalse(grab_ticket.should_follow_after(msg, 0.1))


class PickAffordableTierTest(unittest.TestCase):
    """积分不够时降档：改挑买得起的最高档；够用/都买不起则不动；永不升档"""

    def test_affordable_keeps_tier(self):
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 6), "11")
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 340), "11")
        self.assertEqual(grab_ticket.pick_affordable_tier("11", None), "11")

    def test_downgrades_to_highest_affordable(self):
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 5), "10")   # 曹理德 12-09：5 分
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 4), "10")
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 3), "9")
        self.assertEqual(grab_ticket.pick_affordable_tier("10", 3), "9")
        self.assertEqual(grab_ticket.pick_affordable_tier("10", 2), "9")

    def test_cannot_afford_anything_keeps_tier(self):
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 1), "11")
        self.assertEqual(grab_ticket.pick_affordable_tier("11", 0), "11")
        self.assertEqual(grab_ticket.pick_affordable_tier("9", 1), "9")

    def test_never_upgrades(self):
        self.assertEqual(grab_ticket.pick_affordable_tier("9", 100), "9")
        self.assertEqual(grab_ticket.pick_affordable_tier("10", 100), "10")


class JudgeWindowTest(unittest.TestCase):
    """档位窗口判定：run / late / far（纯函数）"""

    MW = 60_000

    def check(self, now, state, slot):
        got_state, got_slot, ms = grab_ticket.judge_window(now, self.MW)
        self.assertEqual(got_state, state, f"{now}")
        self.assertEqual(got_slot, slot, f"{now}")
        return ms

    def test_25s_before_slot_runs(self):
        ms = self.check(datetime(2026, 12, 10, 6, 59, 35), "run", datetime(2026, 12, 10, 7, 0))
        self.assertAlmostEqual(ms, 25_000, delta=1)

    def test_exactly_60s_boundary(self):
        self.check(datetime(2026, 12, 10, 6, 59, 0), "run", datetime(2026, 12, 10, 7, 0))
        self.check(datetime(2026, 12, 10, 6, 58, 59), "far", datetime(2026, 12, 10, 7, 0))

    def test_exactly_on_slot_runs(self):
        ms = self.check(datetime(2026, 12, 10, 7, 0, 0), "run", datetime(2026, 12, 10, 7, 0))
        self.assertEqual(ms, 0)

    def test_within_grace_runs(self):
        ms = self.check(datetime(2026, 12, 10, 7, 0, 2, 900_000), "run", datetime(2026, 12, 10, 7, 0))
        self.assertAlmostEqual(ms, -2900, delta=1)

    def test_just_past_grace_is_late(self):
        # 12-06 137-11点半：11:29:58 启动，校验耗时越过了 11:30:00
        ms = self.check(datetime(2026, 12, 6, 11, 30, 8), "late", datetime(2026, 12, 6, 11, 30))
        self.assertAlmostEqual(ms, 8000, delta=1)

    def test_17h_task_queued_by_panel_is_late(self):
        # 12-06 137-17点：被面板并发上限排队，17:00:18 才启动
        ms = self.check(datetime(2026, 12, 6, 17, 0, 18), "late", datetime(2026, 12, 6, 17, 0))
        self.assertAlmostEqual(ms, 18_000, delta=1)

    def test_minutes_after_slot_still_late_then_far(self):
        slot = datetime(2026, 12, 6, 17, 0)
        self.check(datetime(2026, 12, 6, 17, 9, 59), "late", slot)
        nxt = datetime(2026, 12, 7, 7, 0)
        self.check(datetime(2026, 12, 6, 17, 11, 0), "far", nxt)

    def test_midday_manual_is_far(self):
        ms = self.check(datetime(2026, 12, 6, 12, 0), "far", datetime(2026, 12, 6, 17, 0))
        self.assertAlmostEqual(ms, 5 * 3600_000, delta=1)

    def test_just_after_midnight(self):
        # 最近档位是昨天 17:00，下一档今天 07:00
        self.check(datetime(2026, 12, 10, 0, 30), "far", datetime(2026, 12, 10, 7, 0))

    def test_messages_name_the_cause(self):
        slot = datetime(2026, 12, 6, 17, 0)
        late = grab_ticket.late_message(slot, 18_000)
        self.assertIn("本场档位 2026-12-06 17:00:00 已过 18 秒", late)
        self.assertIn("并发", late)          # 点明面板并发上限排队这一常见原因
        far = grab_ticket.far_message(slot, 5 * 3600_000 + 30_000, 60)
        self.assertIn("5h00m", far)
        self.assertIn("≤60s", far)
        self.assertIn("now", far)


class FindAwardSinceTest(unittest.TestCase):
    """卡券记录筛选：按领取时间挑出本场/今日新入账的券"""

    R = [
        {"create_time": "2026-12-06 07:00:00", "exchange_name": "绿色出行6元抵扣券"},
        {"create_time": "2026-12-09 17:00:13", "exchange_name": "绿色出行6元抵扣券"},
        {"create_time": "2026-12-10 07:00:05", "exchange_name": "绿色出行6元抵扣券"},
        {"create_time": None},
        {"create_time": "昨天"},
    ]

    def test_this_run_only(self):
        hits = grab_ticket.find_award_since(
            self.R, datetime(2026, 12, 10, 7, 0) - timedelta(minutes=3))
        self.assertEqual([h["create_time"] for h in hits], ["2026-12-10 07:00:05"])

    def test_whole_day_sorted_ascending(self):
        hits = grab_ticket.find_award_since(self.R, datetime(2026, 12, 9, 0, 0))
        self.assertEqual([h["create_time"] for h in hits],
                         ["2026-12-09 17:00:13", "2026-12-10 07:00:05"])

    def test_empty_and_none(self):
        self.assertEqual(grab_ticket.find_award_since(None, datetime(2026, 12, 10)), [])
        self.assertEqual(grab_ticket.find_award_since([], datetime(2026, 12, 10)), [])


class ReportResultTest(unittest.TestCase):
    """抢后确认：以卡券记录为准，不以响应文案为准"""

    T7 = datetime(2026, 12, 10, 7, 0)
    T17 = datetime(2026, 12, 10, 17, 0)
    REC7 = {"create_time": "2026-12-10 07:00:13", "exchange_name": "绿色出行6元抵扣券"}
    TIMEOUT_MSG = "失败: 上游请求失败: ReadTimeout"

    def setUp(self):
        grab_ticket.EXCHANGE_ID = "11"

    def run_report(self, msgs, results, target=T7):
        """results: 每次 OL83 查询的返回值列表（元素为记录列表或 None），按调用次序弹出。
        返回 (日志文本, 查询次数)"""
        seq = list(results)
        with patch.object(grab_ticket, "fetch_award_records", side_effect=lambda _t: seq.pop(0)) as fetch, \
             patch.object(grab_ticket, "log_print") as log, \
             patch.object(grab_ticket.time, "sleep"):
            grab_ticket.report_result(target, [(i + 1, -70 + i * 40, 9000, m) for i, m in enumerate(msgs)])
        return "\n".join(str(c.args[0]) for c in log.call_args_list), fetch.call_count

    def test_plain_loss(self):
        text, n = self.run_report(["手慢啦，优惠券被抢光了"] * 3, [[]])
        self.assertIn("✘ 未获得券（券被抢光）", text)
        self.assertEqual(n, 1)   # 结果确定，只查一次

    def test_lack_of_points_reason(self):
        text, _ = self.run_report(["对不起，您的积分不足", "手慢啦，优惠券被抢光了"], [[]])
        self.assertIn("✘ 未获得券（积分不足）", text)

    def test_timeout_may_have_won_unseen(self):
        """超时的那一发在服务端可能已成功：结果未定就多查两次，把隐藏的成功挖出来"""
        text, n = self.run_report([self.TIMEOUT_MSG] * 5, [[], [], [self.REC7]])
        self.assertIn("✔ 已获得 绿色出行6元抵扣券 ×1（2026-12-10 07:00:13 入账）", text)
        self.assertEqual(n, 3)

    def test_timeout_confirmed_loss(self):
        text, n = self.run_report([self.TIMEOUT_MSG, "手慢啦，优惠券被抢光了"], [[], [], []])
        self.assertIn("✘ 未获得券（券被抢光）", text)
        self.assertEqual(n, 3)

    def test_already_redeemed_today(self):
        """晚场回「每天最多兑换1次」：说明早场已兑换，明示入账时间"""
        text, _ = self.run_report(["对不起，实名用户每天最多兑换1次绿色出行抵扣券"] * 3,
                                  [[self.REC7]], target=self.T17)
        self.assertIn("○ 本场未获得；今日已兑换过（2026-12-10 07:00:13 入账）", text)

    def test_success_response_but_record_not_synced(self):
        text, _ = self.run_report(["兑换成功"], [[]])
        self.assertIn("✔ 响应为兑换成功", text)
        self.assertIn("以 App 内", text)

    def test_query_failure_is_explicit(self):
        text, _ = self.run_report(["手慢啦，优惠券被抢光了"], [None])
        self.assertIn("未能确认", text)

    def test_now_mode_uses_recent_window(self):
        now = datetime.now().replace(microsecond=0)
        rec = {"create_time": now.strftime("%Y-%m-%d %H:%M:%S"), "exchange_name": "绿色出行6元抵扣券"}
        text, _ = self.run_report(["手慢啦，优惠券被抢光了"], [[rec]], target=None)
        self.assertIn("✔ 已获得", text)


class ParseIntegralTest(unittest.TestCase):
    def test_values(self):
        self.assertEqual(grab_ticket.parse_integral("345"), 345)
        self.assertEqual(grab_ticket.parse_integral(12), 12)
        self.assertEqual(grab_ticket.parse_integral(" 7 "), 7)

    def test_invalid(self):
        for v in (None, "", "abc", "12.5"):
            self.assertIsNone(grab_ticket.parse_integral(v))


class MainFlowTest(unittest.TestCase):
    """main() 流程：窗口判定前置、预热条数随发数、积分预检降档后才发射"""

    ENV = {"HANGGONG_ACC": "t1", "HANGGONG_USER_ID_t1": "LN"}
    T7 = datetime(2026, 12, 10, 7, 0)

    def setUp(self):
        grab_ticket.EXCHANGE_ID = "11"
        grab_ticket.NO_FALLBACK = False

    def tearDown(self):
        grab_ticket.EXCHANGE_ID = "11"
        grab_ticket.NO_FALLBACK = False
        grab_ticket.RUN_COUNT = 3

    def test_late_start_exits_before_any_network(self):
        """12-06 137-17点：被面板排队到 17:00:18 才启动——不发任何请求直接退出并点明原因"""
        slot = datetime(2026, 12, 6, 17, 0)
        with patch.dict(os.environ, self.ENV), \
             patch.object(grab_ticket, "judge_window", return_value=("late", slot, 18_000)), \
             patch.object(grab_ticket, "resolve_ses_id") as resolve:
            with self.assertRaises(SystemExit) as cm:
                grab_ticket.main()
        self.assertIn("已过 18 秒", str(cm.exception))
        self.assertIn("并发", str(cm.exception))
        resolve.assert_not_called()

    def test_far_start_exits(self):
        with patch.dict(os.environ, self.ENV), \
             patch.object(grab_ticket, "judge_window", return_value=("far", self.T7, 5 * 3600_000)), \
             patch.object(grab_ticket, "resolve_ses_id") as resolve:
            with self.assertRaises(SystemExit) as cm:
                grab_ticket.main()
        self.assertIn("不挂长等待", str(cm.exception))
        resolve.assert_not_called()

    def test_warm_count_follows_shot_count(self):
        info = {"result": "0", "name": "曹理德", "remain_integral": "340"}
        with patch.dict(os.environ, self.ENV), \
             patch.object(grab_ticket, "judge_window", return_value=("run", self.T7, 20_000)), \
             patch.object(grab_ticket, "resolve_ses_id", return_value=("ses", "凭据中心(x)", "")), \
             patch.object(grab_ticket, "query_user_info", return_value=info), \
             patch.object(grab_ticket, "wait_until_target", return_value=(True, 5)) as wait, \
             patch.object(grab_ticket, "job") as job:
            grab_ticket.main()
        self.assertEqual(wait.call_args.kwargs["warm_n"], 5)   # 早场 5 发 → 预热 5 条
        self.assertEqual(job.call_args.args[0], self.T7)

    def _run_now(self, remain, no_fallback=False):
        info = {"result": "0", "name": "曹理德", "remain_integral": remain}
        seen = []

        def fake_exchange():
            seen.append(grab_ticket.EXCHANGE_ID)
            return {"msg": "兑换成功"}, None

        with patch.dict(os.environ, self.ENV), \
             patch.object(grab_ticket, "NO_FALLBACK", no_fallback), \
             patch.object(grab_ticket, "resolve_ses_id", return_value=("ses", "凭据中心(x)", "")), \
             patch.object(grab_ticket, "query_user_info", return_value=info), \
             patch.object(grab_ticket, "exchange_with_retry", side_effect=fake_exchange), \
             patch.object(grab_ticket, "fetch_award_records", return_value=[]), \
             patch.object(grab_ticket, "log_print") as log, \
             patch.object(grab_ticket.time, "sleep"), \
             patch.object(sys, "argv", ["grab_ticket.py", "now"]):
            grab_ticket.main()
        return seen, "\n".join(str(c.args[0]) for c in log.call_args_list)

    def test_low_balance_downgrades_before_firing(self):
        """曹理德 12-09 早场：5 分买不起 6 元券 → 开抢前就改抢 4 元券"""
        seen, text = self._run_now("5")
        self.assertEqual(set(seen), {"10"})
        self.assertEqual(grab_ticket.EXCHANGE_ID, "10")
        self.assertIn("自动降档改抢 4元券", text)

    def test_no_fallback_keeps_tier_and_warns(self):
        seen, text = self._run_now("5", no_fallback=True)
        self.assertEqual(set(seen), {"11"})
        self.assertIn("不降档", text)

    def test_enough_balance_keeps_tier(self):
        seen, text = self._run_now("6")
        self.assertEqual(set(seen), {"11"})
        self.assertIn("当前积分: 6", text)
        self.assertNotIn("降档", text)

    def test_cannot_afford_anything_warns(self):
        seen, text = self._run_now("1")
        self.assertEqual(set(seen), {"11"})
        self.assertIn("连 2元券都不够", text)

    def test_missing_balance_is_tolerated(self):
        seen, text = self._run_now(None)
        self.assertEqual(set(seen), {"11"})
        self.assertNotIn("当前积分", text)


class CachedKeyTest(unittest.TestCase):
    """RSA 密钥对象只解析一次：容器内单次解析私钥约 17ms，抢票齐发时每发都付不起"""

    def test_module_keys_skip_import(self):
        with patch.object(hz_common.RSA, "import_key", side_effect=AssertionError("重复解析密钥")):
            hz_common.rsa_encrypt(hz_common.ENCRYPTION_PUBLIC_KEY_PEM, "M" * 24)
            hz_common.rsa_sha256_sign(hz_common.SIGNING_PRIVATE_KEY_PEM, "payload")

    def test_signature_verifies(self):
        sig = base64.b64decode(hz_common.rsa_sha256_sign(hz_common.SIGNING_PRIVATE_KEY_PEM, "payload"))
        pub = hz_common._SIGN_PRIV_KEY.publickey()
        pkcs1_15.new(pub).verify(SHA256.new(b"payload"), sig)   # 不抛异常即通过

    def test_other_pem_still_parsed(self):
        pem = hz_common._SIGN_PRIV_KEY.export_key().decode()
        with patch.object(hz_common.RSA, "import_key", wraps=hz_common.RSA.import_key) as imp:
            hz_common.rsa_sha256_sign(pem, "payload")
        self.assertEqual(imp.call_count, 1)


class IsTransientTest(unittest.TestCase):
    """瞬时失败判定：超时/5xx 补试，业务失败不补试"""

    def test_timeouts(self):
        for msg in ("上游请求失败: ReadTimeout", "ConnectTimeout", "SocketTimeout"):
            self.assertTrue(grab_ticket._is_transient(msg))

    def test_gateway_5xx(self):
        self.assertTrue(grab_ticket._is_transient("上游响应异常 (HTTP 502)"))
        self.assertTrue(grab_ticket._is_transient("上游响应异常 (HTTP 503)"))

    def test_business_failure_not_transient(self):
        self.assertFalse(grab_ticket._is_transient("手慢啦，优惠券被抢光了"))
        self.assertFalse(grab_ticket._is_transient("请先登录"))


class FollowModeTest(unittest.TestCase):
    """跟随判定：只有「活动还未开始」需要咬住放券时刻重发（11-22 事故回归）"""

    def test_not_started_variants(self):
        self.assertTrue(grab_ticket.is_not_started("活动还未开始！"))
        self.assertTrue(grab_ticket.is_not_started("活动未开始"))
        self.assertTrue(grab_ticket.is_not_started("尚未开始"))

    def test_other_results(self):
        # 这些结果直接完成，禁止误入跟随循环
        self.assertFalse(grab_ticket.is_not_started("手慢啦，优惠券被抢光了"))
        self.assertFalse(grab_ticket.is_not_started("兑换成功"))
        self.assertFalse(grab_ticket.is_not_started("请勿重复提交"))
        self.assertFalse(grab_ticket.is_not_started("请先登录"))
        self.assertFalse(grab_ticket.is_not_started(""))


class ExchangeWithRetryTest(unittest.TestCase):
    """瞬时失败补试一次；业务失败立即放弃"""

    def setUp(self):
        grab_ticket.LOGIN_NAME = "test"
        grab_ticket.USER_ID = "test"
        grab_ticket.SES_ID = "ses"
        grab_ticket.EXCHANGE_ID = "11"

    def test_transient_then_success(self):
        resp_ok = {"msg": "兑换成功"}
        with patch.object(grab_ticket, "exchange_once",
                          side_effect=[grab_ticket.HzApiError("上游请求失败: ReadTimeout"), resp_ok]), \
             patch.object(grab_ticket.time, "sleep"):
            data, err = grab_ticket.exchange_with_retry()
        self.assertIsNone(err)
        self.assertEqual(data["msg"], "兑换成功")

    def test_transient_twice_gives_up(self):
        with patch.object(grab_ticket, "exchange_once",
                          side_effect=grab_ticket.HzApiError("上游请求失败: ReadTimeout")), \
             patch.object(grab_ticket.time, "sleep"):
            data, err = grab_ticket.exchange_with_retry()
        self.assertIsNone(data)
        self.assertIn("ReadTimeout", err)

    def test_business_failure_no_retry(self):
        calls = []
        def _once(*a):
            calls.append(1)
            raise grab_ticket.HzApiError("手慢啦，优惠券被抢光了")
        with patch.object(grab_ticket, "exchange_once", side_effect=_once), \
             patch.object(grab_ticket.time, "sleep"):
            data, err = grab_ticket.exchange_with_retry()
        self.assertEqual(len(calls), 1)   # 业务失败只打一发
        self.assertIn("被抢光", err)


class ResolveSesIdTest(unittest.TestCase):
    """会话解析：凭据中心优先 → env 回退 → 全无报错"""

    def test_center_first(self):
        with patch.object(hz_common, "fetch_credential",
                          return_value=("ses_from_center", "张三", "")):
            ses, source, _ = hz_common.resolve_ses_id("L", "fallback", "137")
        self.assertEqual(ses, "ses_from_center")
        self.assertIn("凭据中心", source)

    def test_fallback_to_env(self):
        with patch.object(hz_common, "fetch_credential", return_value=None):
            ses, source, _ = hz_common.resolve_ses_id("L", "fallback_ses", "137")
        self.assertEqual(ses, "fallback_ses")
        self.assertIn("环境变量", source)

    def test_no_source_raises(self):
        with patch.object(hz_common, "fetch_credential", return_value=None):
            with self.assertRaises(hz_common.HzApiError):
                hz_common.resolve_ses_id("L", "", "137")


class SanitizeDeviceTest(unittest.TestCase):
    """设备字段校验逻辑存在于 Web 版 hz_api.py（参数化入口）；
    Server_Scripts 的 UA 直接来自凭据库，无本地构造，无需测试。"""
    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
