# -*- coding: utf-8 -*-
"""网段好友 IP 设置：解析 / 展开 / 分批探测（1.10.15）。"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.net.subnet import (  # noqa: E402
    MAX_ADDRESSES,
    SubnetScanConfig,
    SubnetScanner,
    build_targets,
    chunked,
    expand_ip_list,
    expand_ranges,
    format_range,
    parse_ipv4,
    parse_range,
    parse_target,
)


class TestParse(unittest.TestCase):
    def test_ipv4_valid_and_invalid(self) -> None:
        self.assertEqual(parse_ipv4("192.168.2.10"), 0xC0A8020A)
        self.assertIsNone(parse_ipv4("256.1.1.1"))
        self.assertIsNone(parse_ipv4("1.2.3"))
        self.assertIsNone(parse_ipv4(""))
        self.assertIsNone(parse_ipv4("a.b.c.d"))

    def test_range_single_and_pair(self) -> None:
        self.assertEqual(parse_range("192.168.2.7"), (parse_ipv4("192.168.2.7"),) * 2)
        self.assertEqual(
            parse_range(" 192.168.2.1 - 192.168.2.3 "),
            (parse_ipv4("192.168.2.1"), parse_ipv4("192.168.2.3")),
        )
        self.assertEqual(format_range(*parse_range("192.168.2.1-192.168.2.3")), "192.168.2.1-192.168.2.3")
        self.assertEqual(format_range(*parse_range("192.168.2.7")), "192.168.2.7")
        self.assertIsNone(parse_range("192.168.2.9-192.168.2.1"), "倒序非法")
        self.assertIsNone(parse_range("192.168.2.1-"))
        self.assertIsNone(parse_range("nonsense"))

    def test_target_with_port(self) -> None:
        self.assertEqual(parse_target("192.168.2.7"), ("192.168.2.7", None))
        self.assertEqual(parse_target("192.168.2.7:2426"), ("192.168.2.7", 2426))
        self.assertIsNone(parse_target("192.168.2.7:0"))
        self.assertIsNone(parse_target("192.168.2.7:abc"))
        self.assertIsNone(parse_target(":2426"))

    def test_expand_ranges_dedupes_and_limits(self) -> None:
        targets, truncated = expand_ranges(["192.168.2.1-192.168.2.3", "192.168.2.2", "bad", ""])
        self.assertFalse(truncated)
        self.assertEqual(
            [t[0] for t in targets], ["192.168.2.1", "192.168.2.2", "192.168.2.3"]
        )
        self.assertTrue(all(port is None for _host, port in targets))

        small, cut = expand_ranges(["10.0.0.1-10.0.0.255"], limit=10)
        self.assertTrue(cut)
        self.assertEqual(len(small), 10)

    def test_expand_ip_list_keeps_port_and_dedupes(self) -> None:
        out = expand_ip_list(["192.168.2.7", "192.168.2.7:2426", "192.168.2.7", "x"])
        self.assertEqual(out, [("192.168.2.7", None), ("192.168.2.7", 2426)])

    def test_build_targets_combines_only_when_ip_list_enabled(self) -> None:
        cfg = SubnetScanConfig(ranges=["10.1.1.1-10.1.1.2"], ip_list=["10.9.9.9"], use_ip_list=False)
        targets, _ = build_targets(cfg)
        self.assertEqual([t[0] for t in targets], ["10.1.1.1", "10.1.1.2"])

        cfg.use_ip_list = True
        targets, _ = build_targets(cfg)
        self.assertEqual([t[0] for t in targets], ["10.1.1.1", "10.1.1.2", "10.9.9.9"])

    def test_build_targets_dedupes_overlap(self) -> None:
        cfg = SubnetScanConfig(ranges=["10.1.1.1-10.1.1.1"], ip_list=["10.1.1.1"], use_ip_list=True)
        targets, _ = build_targets(cfg)
        self.assertEqual(len(targets), 1)

    def test_chunked(self) -> None:
        self.assertEqual(list(chunked([1, 2, 3, 4, 5], 2)), [[1, 2], [3, 4], [5]])
        self.assertEqual(list(chunked([], 2)), [])


class TestScanner(unittest.TestCase):
    def test_batches_and_interval(self) -> None:
        sent = []
        slept = []

        def probe(host, port):
            sent.append((host, port))
            return True

        cfg = SubnetScanConfig(
            ranges=["10.0.0.1-10.0.0.5"],
            batch_enabled=True,
            batch_size=2,
            batch_interval=1.5,
        )
        scanner = SubnetScanner(
            probe, lambda: cfg, wait=lambda s: slept.append(s) or False
        )
        stats = scanner.run_once()
        self.assertEqual(stats["targets"], 5)
        self.assertEqual(stats["batches"], 3)
        self.assertEqual(stats["sent"], 5)
        self.assertEqual(len(sent), 5)
        # 3 批之间只该等 2 次（最后一批后面不等）
        total_sleep = sum(slept)
        self.assertAlmostEqual(total_sleep, 3.0, places=6)

    def test_batch_disabled_sends_in_one_shot(self) -> None:
        slept = []
        cfg = SubnetScanConfig(
            ranges=["10.0.0.1-10.0.0.5"], batch_enabled=False, batch_size=2, batch_interval=9.0
        )
        scanner = SubnetScanner(
            lambda host, port: True, lambda: cfg, wait=lambda s: slept.append(s) or False
        )
        stats = scanner.run_once()
        self.assertEqual(stats["batches"], 1)
        self.assertEqual(slept, [])

    def test_empty_config_sends_nothing(self) -> None:
        calls = []
        scanner = SubnetScanner(
            lambda h, p: calls.append(h) or True,
            lambda: SubnetScanConfig(),
            wait=lambda s: False,
        )
        stats = scanner.run_once()
        self.assertEqual(stats["targets"], 0)
        self.assertEqual(calls, [])

    def test_ip_list_targets_carry_port(self) -> None:
        seen = []
        cfg = SubnetScanConfig(ip_list=["10.0.0.9:2427"], use_ip_list=True)
        scanner = SubnetScanner(
            lambda h, p: seen.append((h, p)) or True, lambda: cfg, wait=lambda s: False
        )
        scanner.run_once()
        self.assertEqual(seen, [("10.0.0.9", 2427)])

    def test_thread_runs_on_trigger_and_stops_cleanly(self) -> None:
        done = threading.Event()
        count = {"n": 0}

        def probe(host, port):
            count["n"] += 1
            if count["n"] >= 3:
                done.set()
            return True

        cfg = SubnetScanConfig(ranges=["10.0.0.1-10.0.0.3"], batch_enabled=False)
        scanner = SubnetScanner(probe, lambda: cfg)
        scanner.start()
        try:
            self.assertTrue(scanner.running)
            scanner.trigger()
            self.assertTrue(done.wait(3.0), "触发后应发出探测")
        finally:
            scanner.stop()
        self.assertFalse(scanner.running)
        self.assertGreaterEqual(scanner.stats()["cycles"], 1)

    def test_stop_interrupts_interval_sleep(self) -> None:
        cfg = SubnetScanConfig(
            ranges=["10.0.0.1-10.0.0.4"],
            batch_enabled=True,
            batch_size=1,
            batch_interval=30.0,
        )
        scanner = SubnetScanner(lambda h, p: True, lambda: cfg)
        started = threading.Event()

        def slow_probe(h, p):
            started.set()
            return True

        scanner._probe = slow_probe  # noqa: SLF001 - 测试注入
        scanner.start()
        try:
            scanner.trigger()
            self.assertTrue(started.wait(2.0))
            t0 = time.monotonic()
            scanner.stop(wait=3.0)
            self.assertLess(time.monotonic() - t0, 2.0, "stop() 不该干等 30 秒间隔")
        finally:
            scanner.stop()


if __name__ == "__main__":
    unittest.main()
