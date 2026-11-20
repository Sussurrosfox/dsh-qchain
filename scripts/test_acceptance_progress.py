import io, json, os, shutil, sys, tempfile, unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from workflow.nodes import delivery_nodes as dn  # noqa: E402


def _write_acceptance(self_dir, scope, conclusion):
    p = os.path.join(self_dir, ".pd", "acceptance")
    os.makedirs(p, exist_ok=True)
    with open(os.path.join(p, scope + ".json"), "w", encoding="utf-8") as f:
        json.dump({"conclusion": conclusion, "issues": []}, f, ensure_ascii=False)


class TestAcceptanceProgressReset(unittest.TestCase):
    r"""Fix T：验收轮次上限只掐「原地打转」，不掐「有进展的级联返修」。

    事故复盘（3.1.1 学案）：四节里 sec0/sec2 已修成 PASS，sec1/sec3/sec4 仍
    在返修，累计轮次 9 > 上限 8 被熔断——而每轮其实都在推进。这里把「已
    PASS 的切片集合」当进展指纹，集合严格变大即把轮次计数归零。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qchain_round_")
        self.self_dir = os.path.join(self.dir, "self")
        os.makedirs(self.self_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_fingerprint_collects_only_pass_scopes(self):
        _write_acceptance(self.self_dir, "sec0", "PASS")
        _write_acceptance(self.self_dir, "sec1", "REVISE")
        _write_acceptance(self.self_dir, "sec2", "PASS")
        got = dn._pass_scope_fingerprint(self.self_dir, ["sec0", "sec1", "sec2"])
        self.assertEqual(got, frozenset({"sec0", "sec2"}))

    def test_fingerprint_tolerates_missing_and_broken_files(self):
        _write_acceptance(self.self_dir, "sec0", "PASS")
        bad = os.path.join(self.self_dir, ".pd", "acceptance", "sec1.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write("{oops")
        got = dn._pass_scope_fingerprint(self.self_dir, ["sec0", "sec1", "sec9"])
        self.assertEqual(got, frozenset({"sec0"}))

    def test_progress_resets_rounds_and_halts_only_without_progress(self):
        r"""同一份切片集合不重复归零：有进展时计数归零，无进展才继续累加。"""
        _write_acceptance(self.self_dir, "sec0", "PASS")
        _write_acceptance(self.self_dir, "sec1", "REVISE")
        state = {
            "self_dir": self.self_dir,
            "project_root": self.dir,
            "expected_sections": ["sec0", "sec1"],
            "acceptance_rounds": 9,
            "acceptance_progress": [],
            "output_format": "pdf",
        }
        # 第一轮：指纹 {sec0} 相对空集合有进展 → 轮次计数归零（不再 9 → 10 熔断）
        out = dn.node_t4_verify_acceptance(dict(state))
        self.assertEqual(sorted(out.get("acceptance_progress") or []), ["sec0"])
        self.assertTrue(any("验收轮次计数归零" in h for h in out.get("history") or []))
        self.assertNotEqual(out.get("stage"), "HALTED")
        # 第二轮：指纹与上一轮相同 → 无进展，不重复归零
        state2 = dict(state, acceptance_rounds=out.get("acceptance_rounds"),
                      acceptance_progress=out.get("acceptance_progress"))
        out2 = dn.node_t4_verify_acceptance(dict(state2))
        self.assertFalse(any("验收轮次计数归零" in h
                             for h in (out2.get("history") or [])[len(out.get("history") or []):]))
        self.assertEqual(out2.get("acceptance_rounds"), out.get("acceptance_rounds"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
