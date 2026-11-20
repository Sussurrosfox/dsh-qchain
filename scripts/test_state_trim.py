# -*- coding: utf-8 -*-
"""Y：状态瘦身（history / dispatch_history 保留尾部并截断单条）的用例。

事故背景见 workflow/graph.py 的「状态瘦身」段落：history 只增不减，而 LangGraph
每步把整个 channel 新值写进 writes，导致 checkpoint 库按 O(步数 × 长度) 膨胀
（本项目单线程 14.8 GB）。
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
if PLUGIN not in sys.path:
    sys.path.insert(0, PLUGIN)

from workflow.graph import (  # noqa: E402
    DISPATCH_HISTORY_MAX_ENTRIES,
    HISTORY_MAX_CHARS,
    HISTORY_MAX_ENTRIES,
    HISTORY_TRIM_MARK,
    trim_history_entries,
    trim_state_patch,
)


class TrimHistoryTest(unittest.TestCase):
    def test_over_limit_keeps_tail_and_preserves_order(self):
        items = ["第 %d 行" % i for i in range(HISTORY_MAX_ENTRIES + 20)]
        out = trim_history_entries(items)
        self.assertEqual(len(out), HISTORY_MAX_ENTRIES)
        self.assertEqual(out[-1], "第 %d 行" % (HISTORY_MAX_ENTRIES + 19))
        self.assertEqual(out[0], "第 20 行")

    def test_under_limit_untouched(self):
        items = ["a", "b", "c"]
        self.assertEqual(trim_history_entries(items), items)

    def test_long_entry_truncated_with_marker(self):
        items = ["短", "x" * (HISTORY_MAX_CHARS + 500)]
        out = trim_history_entries(items)
        self.assertEqual(out[0], "短")
        self.assertTrue(out[1].startswith("x" * 100))
        self.assertIn("超长条目已截断", out[1])
        self.assertIn(str(HISTORY_MAX_CHARS + 500), out[1])
        self.assertLess(len(out[1]), HISTORY_MAX_CHARS + 100)

    def test_dispatch_history_uses_its_own_limit(self):
        entries = [{"i": i} for i in range(DISPATCH_HISTORY_MAX_ENTRIES + 5)]
        out = trim_history_entries(entries, max_entries=DISPATCH_HISTORY_MAX_ENTRIES)
        self.assertEqual(len(out), DISPATCH_HISTORY_MAX_ENTRIES)
        self.assertEqual(out[-1]["i"], DISPATCH_HISTORY_MAX_ENTRIES + 4)

    def test_non_list_input_returned_as_is(self):
        self.assertIsNone(trim_history_entries(None))
        self.assertEqual(trim_history_entries("abc"), "abc")

    def test_input_list_not_mutated(self):
        items = ["x" * (HISTORY_MAX_CHARS + 10)]
        before = items[0]
        trim_history_entries(items)
        self.assertEqual(items[0], before)


class TrimStatePatchTest(unittest.TestCase):
    def test_patch_history_trimmed(self):
        patch = {"stage": "T2", "history": ["h%d" % i for i in range(HISTORY_MAX_ENTRIES + 5)]}
        out = trim_state_patch(patch)
        self.assertEqual(out["stage"], "T2")
        self.assertEqual(len(out["history"]), HISTORY_MAX_ENTRIES)

    def test_patch_dispatch_history_trimmed(self):
        patch = {"dispatch_history": [{"i": i} for i in range(DISPATCH_HISTORY_MAX_ENTRIES + 3)]}
        out = trim_state_patch(patch)
        self.assertEqual(len(out["dispatch_history"]), DISPATCH_HISTORY_MAX_ENTRIES)

    def test_patch_without_history_untouched(self):
        patch = {"stage": "T3", "issues": [1, 2, 3]}
        self.assertEqual(trim_state_patch(patch), {"stage": "T3", "issues": [1, 2, 3]})

    def test_non_dict_patch_returned(self):
        self.assertIsNone(trim_state_patch(None))
        self.assertEqual(trim_state_patch([1, 2]), [1, 2])

    def test_marker_template_renders_length(self):
        out = trim_history_entries(["y" * (HISTORY_MAX_CHARS + 1)])[0]
        self.assertIn(HISTORY_TRIM_MARK % (HISTORY_MAX_CHARS + 1), out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
