"""``linx.net.port_diag`` 的解析与文案测试。

重点是"两种失败别混为一谈"：10013（落在系统保留段）与 10048（真被占用）
必须给出**不同且可执行**的提示。文案里出现"被占用"三个字而实际是保留段，
用户就会去关飞秋 —— 关完照样起不来，这正是本次排查踩到的坑。
"""

from __future__ import annotations

import unittest

from linx.net.port_diag import (
    describe_bind_failure,
    dynamic_range,
    excluded_ranges,
    reserved_range_for,
)

# 本机（中文 Windows 11）netsh 的真实输出片段
ZH_EXCLUDED = """
协议 tcp 端口排除范围

开始端口    结束端口
----------    -----------
      2180        2279
      2280        2379
      2380        2479
      2480        2579
     50000       50059     *

* - 管理的端口排除。
"""

EN_EXCLUDED = """
Protocol tcp Port Exclusion Ranges

Start Port    End Port
----------    --------
      2180        2279
      2380        2479
"""

ZH_DYNAMIC = """
协议 tcp 动态端口范围
---------------------------------
启动端口        : 1024
端口数          : 58977
"""

EN_DYNAMIC = """
Protocol tcp Dynamic Port Range
---------------------------------
Start Port      : 49152
Number of Ports : 16384
"""


class _FakeOsError:
    """不用真的 OSError：``winerror`` 在非 Windows 上构造不出来。"""

    def __init__(self, code: int) -> None:
        self.errno = code
        self.winerror = code

    def __str__(self) -> str:  # describe_bind_failure 会把它拼进首行
        return f"[WinError {self.winerror}] 测试用错误"


def _runner(mapping: dict[str, str]):
    """伪造 netsh：按 ``(show, 子命令, 参数)`` 里的子命令返回文本。"""

    def run(*args: str) -> str:
        return mapping.get(args[1], "")

    return run


class ExcludedRangesTest(unittest.TestCase):
    def test_parses_chinese_output(self) -> None:
        rng = excluded_ranges("tcp", runner=_runner({"excludedportrange": ZH_EXCLUDED}))
        self.assertEqual(rng, [(2180, 2279), (2280, 2379), (2380, 2479),
                               (2480, 2579), (50000, 50059)])

    def test_parses_english_output(self) -> None:
        rng = excluded_ranges("tcp", runner=_runner({"excludedportrange": EN_EXCLUDED}))
        self.assertEqual(rng, [(2180, 2279), (2380, 2479)])

    def test_empty_when_netsh_unavailable(self) -> None:
        self.assertEqual(excluded_ranges("tcp", runner=lambda *a: ""), [])

    def test_reserved_range_for_hits_and_misses(self) -> None:
        run = _runner({"excludedportrange": ZH_EXCLUDED})
        self.assertEqual(reserved_range_for(2425, runner=run), (2380, 2479))
        self.assertIsNone(reserved_range_for(2780, runner=run))
        self.assertIsNone(reserved_range_for(2425, runner=lambda *a: ""))

    def test_proto_is_passed_through_to_netsh(self) -> None:
        seen: list[str] = []

        def run(*args: str) -> str:
            seen.append(args[-1])
            return ""

        reserved_range_for(2425, proto="udp", runner=run)
        self.assertEqual(seen, ["protocol=udp"])

    def test_dynamic_range_returns_inclusive_bounds(self) -> None:
        self.assertEqual(
            dynamic_range("tcp", runner=_runner({"dynamicport": ZH_DYNAMIC})),
            (1024, 60000),          # 1024 + 58977 - 1
        )
        self.assertEqual(
            dynamic_range("tcp", runner=_runner({"dynamicport": EN_DYNAMIC})),
            (49152, 65535),         # Windows 默认值
        )
        self.assertIsNone(dynamic_range("tcp", runner=lambda *a: ""))


class DescribeBindFailureTest(unittest.TestCase):
    def test_reserved_port_is_not_reported_as_occupied(self) -> None:
        text = describe_bind_failure(
            _FakeOsError(10013),
            2425,
            app_name="邻讯",
            runner=_runner({"excludedportrange": ZH_EXCLUDED,
                            "dynamicport": ZH_DYNAMIC}),
        )
        self.assertIn("2380-2479", text, "要告诉用户是哪一段保留了端口")
        self.assertIn("没有被别的程序占用", text)
        self.assertIn("1024-60000", text, "要暴露非默认的动态端口范围")
        self.assertIn("net stop winnat", text)
        self.assertIn("netsh int ipv4 set dynamicport tcp start=49152", text)
        # ★ 关键：不许把保留段说成"被占用"（会误导用户去关飞秋）
        self.assertNotIn("netstat -ano", text)

    def test_10013_without_reserved_range_points_at_exclusive_socket(self) -> None:
        # 排除段存在、但不含 2425 ⇒ 应当落到"被独占"这一支
        text = describe_bind_failure(
            _FakeOsError(10013),
            2425,
            runner=_runner({"excludedportrange": "      50000  50059\n"}),
        )
        self.assertIn("SO_EXCLUSIVEADDRUSE", text)
        self.assertNotIn("netstat -ano", text)

    def test_10048_is_really_occupied(self) -> None:
        text = describe_bind_failure(_FakeOsError(10048), 2425)
        self.assertIn("已经被别的程序占用", text)
        self.assertIn("netstat -ano | findstr :2425", text)
        self.assertNotIn("winnat", text)

    def test_posix_eacces_mentions_privilege(self) -> None:
        text = describe_bind_failure(_FakeOsError(13), 80)
        self.assertIn("CAP_NET_BIND_SERVICE", text)

    def test_unknown_error_keeps_generic_hint(self) -> None:
        text = describe_bind_failure(_FakeOsError(12345), 2425)
        self.assertIn("基本设置", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
