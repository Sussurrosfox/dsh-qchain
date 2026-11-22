#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""test_agent_audit_writers.py — WP-8.2：agent_audit 写者统一（事故固化）。

事故背景
--------
RC-2 引擎（patch_artifact.py）是合法写者但只落 ``.pd/repairs/*.result.json``，
旧 check_agent_audit.py 不消费引擎台账 → 引擎改过的文件在历史 dispatch 证据上
永久 EVIDENCE_STALE（生产现场 5 ERROR），交付门禁必挂且图内无自救路径
（运维得知道去跑 redeliver.py）；``.pd/manual-edits.json``（人工登记）同样
不被消费。本套件把事故现场固化为最小夹具（临时目录、不引用真实路径）：

AUD-01  事故现场（5 stale 证据 + 引擎台账 + 人工登记）→ 全部降 WARNING、
        审计 PASS（redeliver.py 不再是过门禁必需品）
AUD-02  无任何写者覆盖 → EVIDENCE_STALE ERROR 保留（没人合法写过当前盘面
        是必须 FAIL 的）
AUD-03  仅引擎台账 → superseded-by-engine（不提 manual）
AUD-04  仅人工登记（新字段 attested_by + artifact 路径键）→
        superseded-by-manual（批准人署名）
AUD-05  部分覆盖（sec6 引擎改过、sec7 无人覆盖）→ ERROR 保留（all 口径，
        绝不用一个成功产物给整批背书）
AUD-06  证据缺失（ev=None）+ 引擎覆盖 → EVIDENCE_MISSING 降 WARNING
        （不再被当作主 Agent 直写嫌疑 FAIL）
AUD-07  allow_unattested 语义不变：只降 EVIDENCE_MISSING；EVIDENCE_STALE
        任何配置下一律 FAIL
AUD-08  引擎台账 digest 与盘面不符 / ok=false → 不背书，ERROR 保留
AUD-09  旧「被后续派发 superseded」回归（agent 证据覆盖，无引擎/人工）
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import evidence  # noqa: E402
import check_agent_audit as caa  # noqa: E402

OLD_SEC6 = "旧版 sec6：展示数学内 \\fillin 占位。\n"
CUR_SEC6 = "引擎改写后的 sec6：行内填空。\n"
OLD_SEC7 = "旧版 sec7。\n"
CUR_SEC7 = "sec7 当前内容。\n"


def _sha_bytes(data):
    import hashlib

    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class AuditWritersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit-writers-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.self_dir = os.path.join(self.tmp, "self")
        os.makedirs(self.self_dir, exist_ok=True)

    # -- fixture helpers --------------------------------------------------
    def _write_json(self, rel, payload):
        path = os.path.join(self.self_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        return path

    def _write_text(self, rel, text):
        path = os.path.join(self.self_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return path

    def _sha(self, rel):
        return evidence.sha256_file(os.path.join(self.self_dir, rel))

    def _request(self, dispatch_id, artifacts, stage="T2_WRITE", scope="sec6"):
        self._write_json(
            ".pd/agent-requests/%s.json" % dispatch_id,
            {"dispatch_id": dispatch_id, "stage": stage, "scope": scope,
             "artifacts": list(artifacts), "input_digest": "x" * 64})

    def _evidence(self, dispatch_id, digests, status="ok"):
        self._write_json(
            ".pd/agent-calls/%s.json" % dispatch_id,
            {"schema_version": 1, "dispatch_id": dispatch_id,
             "batch_id": "bat-t2-%s" % dispatch_id[-2:],
             "worker": "subagent:author-%s" % dispatch_id[-2:],
             "provider": "", "model": "",
             "started_at": "2026-11-19T00:00:00.000Z",
             "finished_at": "2026-11-19T00:01:00.000Z",
             "duration_ms": 1000, "artifacts_written": list(digests),
             "output_digests": digests, "status": status})

    def _engine_ledger(self, name, written, ok=True, applied_at=None):
        payload = {"schema_version": 1, "self_dir": self.self_dir,
                   "reason": "RC-2 确定性修复", "dry_run": False,
                   "ops": len(written), "written": written, "ok": ok}
        if applied_at:
            payload["applied_at"] = applied_at
        self._write_json(".pd/repairs/%s" % name, payload)

    def _manual(self, edits):
        self._write_json(".pd/manual-edits.json",
                         {"schema_version": 1, "edits": edits})

    def _incident(self, engine=True, manual=True):
        """事故现场最小夹具：5 张 stale 派发单 + 引擎台账 + 人工登记。"""
        self._write_text("sec6.tex", CUR_SEC6)
        for n in range(1, 6):
            did = "dsp-stale-%02d" % n
            self._request(did, ["sec6.tex"])
            self._evidence(did, {"sec6.tex": _sha_bytes(OLD_SEC6)})
        if engine:
            # 事故旧台账无 applied_at（WP-8.1 之后的新台账才有）
            self._engine_ledger("artifact.plan.json.result.json", [{
                "op": "replace_literal", "path": "sec6.tex",
                "before_sha256": _sha_bytes(OLD_SEC6),
                "after_sha256": _sha_bytes(CUR_SEC6), "changed": True}])
        if manual:
            # 事故现场旧形态：section 字段 + edited_by（非 attested_by）
            self._manual([{"section": "sec6",
                           "digest": _sha_bytes(CUR_SEC6),
                           "reason": "引擎确定性修复（RC-2，老师批准）",
                           "edited_by": "老师"}])

    def _audit(self, **kw):
        kw.setdefault("allow_unattested", False)
        return caa.audit_agent_evidence(self.self_dir, **kw)

    @staticmethod
    def _codes(items):
        return [i["code"] for i in items]

    # -- AUD-01 ------------------------------------------------------------
    def test_incident_five_stale_downgrade_to_warning_and_pass(self):
        self._incident(engine=True, manual=True)
        res = self._audit()
        self.assertEqual(res["errors"], [])
        self.assertEqual(self._codes(res["warnings"]),
                         ["EVIDENCE_STALE"] * 5)
        for w in res["warnings"]:
            self.assertIn("superseded-by-engine（台账 "
                          "artifact.plan.json.result.json）", w["detail"])
            self.assertIn("superseded-by-manual（批准人 老师）", w["detail"])
        ck = res["checked"]
        self.assertEqual(ck["dispatches"], 5)
        self.assertEqual(ck["superseded"], 5)
        self.assertEqual(ck["superseded_engine"], 5)
        self.assertEqual(ck["superseded_manual"], 5)
        self.assertEqual(ck["attested"], 0)
        self.assertEqual(ck["unattested"], 0)

    # -- AUD-01b（main 报告面）---------------------------------------------
    def test_incident_report_status_pass_without_redeliver(self):
        self._incident(engine=True, manual=True)
        report_path = os.path.join(self.tmp, "check_agent_audit.json")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = caa.main([self.self_dir, "--json", report_path])
        self.assertEqual(rc, 0)
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["problems"], [])
        self.assertEqual(len(report["warnings"]), 5)
        self.assertEqual(report["evidence"]["checked"]["superseded_engine"], 5)
        self.assertEqual(report["evidence"]["checked"]["superseded_manual"], 5)

    # -- AUD-02 ------------------------------------------------------------
    def test_no_writer_coverage_keeps_five_errors(self):
        self._incident(engine=False, manual=False)
        res = self._audit()
        self.assertEqual(self._codes(res["errors"]),
                         ["EVIDENCE_STALE"] * 5)
        self.assertEqual(res["warnings"], [])
        ck = res["checked"]
        self.assertEqual(ck["superseded"], 0)
        self.assertEqual(ck["superseded_engine"], 0)
        self.assertEqual(ck["superseded_manual"], 0)

    # -- AUD-03 ------------------------------------------------------------
    def test_engine_only_downgrade_mentions_ledger_only(self):
        self._incident(engine=True, manual=False)
        res = self._audit()
        self.assertEqual(res["errors"], [])
        for w in res["warnings"]:
            self.assertIn("superseded-by-engine", w["detail"])
            self.assertNotIn("superseded-by-manual", w["detail"])
        self.assertEqual(res["checked"]["superseded_engine"], 5)
        self.assertEqual(res["checked"]["superseded_manual"], 0)

    # -- AUD-04 ------------------------------------------------------------
    def test_manual_only_with_attested_by_and_artifact_key(self):
        self._incident(engine=False, manual=False)
        self._manual([{"artifact": "sec6.tex",
                       "digest": _sha_bytes(CUR_SEC6),
                       "reason": "老师人工润色",
                       "attested_by": "李老师"}])
        res = self._audit()
        self.assertEqual(res["errors"], [])
        for w in res["warnings"]:
            self.assertIn("superseded-by-manual（批准人 李老师）", w["detail"])
            self.assertNotIn("superseded-by-engine", w["detail"])
        self.assertEqual(res["checked"]["superseded_engine"], 0)
        self.assertEqual(res["checked"]["superseded_manual"], 5)

    # -- AUD-05 ------------------------------------------------------------
    def test_partial_coverage_retains_error_for_uncovered_artifact(self):
        self._incident(engine=True, manual=False)
        # 第六张单：sec6 有引擎覆盖、sec7 没有任何写者 → 整单 ERROR
        self._write_text("sec7.tex", CUR_SEC7)
        self._request("dsp-stale-06", ["sec6.tex", "sec7.tex"], scope="sec6")
        self._evidence("dsp-stale-06",
                       {"sec6.tex": _sha_bytes(OLD_SEC6),
                        "sec7.tex": _sha_bytes(OLD_SEC7)})
        res = self._audit()
        err_ids = [e["dispatch_id"] for e in res["errors"]]
        self.assertEqual(err_ids, ["dsp-stale-06"])
        self.assertIn("sec7.tex", res["errors"][0]["detail"])
        # 5 张全覆盖单照旧降级 WARNING
        self.assertEqual(self._codes(res["warnings"]),
                         ["EVIDENCE_STALE"] * 5)

    # -- AUD-06 ------------------------------------------------------------
    def test_missing_evidence_with_engine_coverage_becomes_warning(self):
        self._incident(engine=True, manual=False)
        self._request("dsp-noev", ["sec6.tex"])
        res = self._audit()
        # 不是 ERROR；也不计入 unattested（它有引擎写者背书）
        miss = [e for e in res["errors"] if e["dispatch_id"] == "dsp-noev"]
        self.assertEqual(miss, [])
        warn = [w for w in res["warnings"]
                if w["dispatch_id"] == "dsp-noev"]
        self.assertEqual(len(warn), 1)
        self.assertEqual(warn[0]["code"], "EVIDENCE_MISSING")
        self.assertIn("superseded-by-engine（台账 "
                      "artifact.plan.json.result.json）", warn[0]["detail"])
        self.assertEqual(res["checked"]["unattested"], 0)
        self.assertEqual(res["checked"]["superseded"], 6)

    # -- AUD-07 ------------------------------------------------------------
    def test_allow_unattested_only_downgrades_evidence_missing(self):
        self._incident(engine=False, manual=False)
        # 一张缺证据（无写者覆盖）+ 一张 stale（无写者覆盖）
        self._request("dsp-noev", ["sec6.tex"])
        res = self._audit(allow_unattested=True)
        self.assertEqual(self._codes(res["errors"]), ["EVIDENCE_STALE"] * 5)
        miss_codes = [w["code"] for w in res["warnings"]]
        self.assertIn("EVIDENCE_MISSING", miss_codes)
        # EVIDENCE_STALE 绝不因 allow_unattested 降级（既有语义不变）
        self.assertNotIn("EVIDENCE_STALE", miss_codes)
        self.assertEqual(res["checked"]["unattested"], 1)
        self.assertEqual(res["checked"]["superseded"], 0)

    # -- AUD-08 ------------------------------------------------------------
    def test_drifted_or_failed_engine_ledger_does_not_attest(self):
        self._incident(engine=False, manual=False)
        # ok=false 的台账整份跳过（patch_artifact 失败不落盘的镜像）
        self._engine_ledger("failed.plan.json.result.json",
                            [{"op": "replace_literal", "path": "sec6.tex",
                              "before_sha256": _sha_bytes(OLD_SEC6),
                              "after_sha256": _sha_bytes(CUR_SEC6),
                              "changed": True}], ok=False)
        res = self._audit()
        self.assertEqual(self._codes(res["errors"]),
                         ["EVIDENCE_STALE"] * 5)
        # ok=true 但 after_sha256 与盘面不符：引擎改过、之后又被别人改走
        # ——这份旧台账不再背书，由更新的写者负责
        self._engine_ledger("drift.plan.json.result.json",
                            [{"op": "replace_literal", "path": "sec6.tex",
                              "before_sha256": _sha_bytes(OLD_SEC6),
                              "after_sha256": "0" * 64, "changed": True}],
                            ok=True)
        res = self._audit()
        self.assertEqual(self._codes(res["errors"]),
                         ["EVIDENCE_STALE"] * 5)
        self.assertEqual(res["checked"]["superseded"], 0)

    # -- AUD-09 ------------------------------------------------------------
    def test_agent_superseded_legacy_behavior_is_unchanged(self):
        # 返修重派：dsp-b 的 ok 证据摘要 == 盘面 → dsp-a 的 stale 降 WARNING
        self._write_text("sec6.tex", CUR_SEC6)
        self._request("dsp-a", ["sec6.tex"])
        self._evidence("dsp-a", {"sec6.tex": _sha_bytes(OLD_SEC6)})
        self._request("dsp-b", ["sec6.tex"])
        self._evidence("dsp-b", {"sec6.tex": _sha_bytes(CUR_SEC6)})
        res = self._audit()
        self.assertEqual(res["errors"], [])
        warn = [w for w in res["warnings"] if w["dispatch_id"] == "dsp-a"]
        self.assertEqual(len(warn), 1)
        self.assertEqual(warn[0]["code"], "EVIDENCE_STALE")
        self.assertIn("已被后续派发 superseded", warn[0]["detail"])
        self.assertNotIn("superseded-by-engine", warn[0]["detail"])
        self.assertNotIn("superseded-by-manual", warn[0]["detail"])
        self.assertEqual(res["checked"]["attested"], 1)  # dsp-b
        self.assertEqual(res["checked"]["superseded"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
