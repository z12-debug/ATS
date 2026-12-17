#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ATS 最小验收测试（全自动，22 条）
============================================================
运行：python tests/test_api.py -v
说明：
- 用临时目录 + 独立端口启动被测服务，不污染演示库 data/ats.db；
- 全部通过 HTTP 接口验证，包含越权、降级、非法跳转、重启、备份恢复；
- 输出每条用例的通过条件与实际结果，可直接作为验收证据。
"""

import json
import os
import re
import shutil
import socket
import subprocess
import hashlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("ATS_TEST_PORT", "8011"))
ROOT = "http://127.0.0.1:%d" % PORT
PY = sys.executable


def call(method, path, cookie=None, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(ROOT + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, resp.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, (json.loads(raw) if raw else {}), exc.headers.get("Set-Cookie", "")


class Server:
    def __init__(self, db_path, backup_dir):
        self.db_path, self.backup_dir, self.proc = db_path, backup_dir, None

    def start(self):
        env = dict(os.environ)
        env["ATS_DB_PATH"] = self.db_path
        env["ATS_BACKUP_DIR"] = self.backup_dir
        env["ATS_PORT"] = str(PORT)
        # 测试必须离线且确定性：用临时配置顶掉仓库里的 config.json，
        # 否则一旦本机配了真实模型密钥，AI 用例会走网络（单次 30s 级）导致超时。
        cfg_path = os.path.join(os.path.dirname(self.db_path), "config.test.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"ai": {"apiKey": "", "baseUrl": "", "model": "", "timeout": 3}}, fh)
        env["ATS_CONFIG"] = cfg_path
        for k in ("ATS_AI_API_KEY", "ATS_AI_BASE_URL", "ATS_AI_MODEL", "ATS_AI_TIMEOUT"):
            env.pop(k, None)
        self.proc = subprocess.Popen([PY, os.path.join(BASE, "server.py")], cwd=BASE, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            try:
                code, data, _ = call("GET", "/api/health")
                if code == 200 and data.get("status") == "ok":
                    return
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError("服务启动超时")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


class AcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 固定端口在「上次测试刚结束 / 另一个实例还在」时会被占用，导致整轮误报。
        # 先探测，占用就换一个空闲端口，避免把环境问题当成用例失败。
        global PORT, ROOT
        probe = socket.socket()
        try:
            probe.settimeout(0.5)
            probe.connect(("127.0.0.1", PORT))
            probe.close()
            probe = socket.socket()
            probe.bind(("127.0.0.1", 0))
            PORT = probe.getsockname()[1]
            ROOT = "http://127.0.0.1:%d" % PORT
            print("[info] 端口 %d 被占用，本轮改用 %d" % (8011, PORT))
        except OSError:
            probe.close()
        cls.tmp = tempfile.mkdtemp(prefix="f4test_")
        cls.server = Server(os.path.join(cls.tmp, "f4_test.db"), os.path.join(cls.tmp, "backups"))
        os.makedirs(os.path.join(cls.tmp, "backups"), exist_ok=True)
        cls.server.start()
        cls.hr = cls.login("hr01", "hr123456")
        cls.iv = cls.login("iv01", "iv123456")
        cls.admin = cls.login("admin", "admin123456")

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def login(cls, u, p):
        code, data, cookie = call("POST", "/api/login", body={"username": u, "password": p})
        assert code == 200, data
        return cookie.split(";")[0]

    def app_of(self, app_id, cookie=None):
        code, data, _ = call("GET", "/api/applications/" + app_id, cookie or self.hr)
        self.assertEqual(code, 200, data)
        return data

    # T01 正常业务：推进阶段
    def test_01_advance_stage_success(self):
        before = self.app_of("A005")["application"]["currentStage"]
        code, data, _ = call("POST", "/api/applications/A005/stage", self.hr,
                             {"toStage": "简历筛选", "note": "资料齐全，进入简历筛选"})
        self.assertEqual(code, 200, data)
        after = self.app_of("A005")["application"]["currentStage"]
        self.assertEqual(before, "简历待处理")
        self.assertEqual(after, "简历筛选")

    # T02 AI 正常 + 人工复核采纳
    def test_02_ai_run_and_adopt(self):
        code, data, _ = call("POST", "/api/applications/A001/ai-run", self.hr, {})
        self.assertEqual(code, 200, data)
        run = data["run"]
        self.assertEqual(run["status"], "SUCCESS")
        self.assertTrue(run["result"]["recommendation"])
        code, data2, _ = call("POST", "/api/ai-runs/%s/review" % run["aiRunId"], self.hr,
                              {"decision": "ADOPT", "comment": "建议合理，按此推进"})
        self.assertEqual(code, 200, data2)
        detail = self.app_of("A001")
        self.assertGreaterEqual(len(detail["reviews"]), 1)

    # T03 权限：面试官直接调用接口推进被拒绝，数据不变
    def test_03_forbidden_direct_call(self):
        before = self.app_of("A002")["application"]["currentStage"]
        code, data, _ = call("POST", "/api/applications/A002/stage", self.iv, {"toStage": "面试安排"})
        self.assertEqual(code, 403, data)
        after = self.app_of("A002")["application"]["currentStage"]
        self.assertEqual(before, after)
        # 审计数据同样属于越权面：面试官不得读取全量操作日志与 AI 运行记录
        for path in ("/api/logs?type=op&limit=5", "/api/logs?type=ai&limit=5", "/api/logs?type=review&limit=5"):
            code, data, _ = call("GET", path, self.iv)
            self.assertEqual(code, 403, "%s 应拒绝面试官，实际 %s %s" % (path, code, data))

        # 管理员：能读审计数据，但不能读候选人材料（两条边界必须分开）
        code, data, _ = call("GET", "/api/applications/A001", self.admin)
        self.assertEqual(code, 403, data)
        code, data, _ = call("GET", "/api/applications", self.admin)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["visible"], 0, data)
        code, runs, _ = call("GET", "/api/logs?type=ai&limit=20", self.admin)
        self.assertEqual(code, 200, runs)
        self.assertTrue(runs["items"], "应有 AI 运行记录可供审计")
        # 能看运行记录 ≠ 能看简历：input_masked 必须按角色裁掉
        self.assertFalse(any("input_masked" in r for r in runs["items"]),
                         "管理员读 /api/logs?type=ai 不应拿到 input_masked")

    # T04 日志：成功与拒绝均可追溯
    def test_04_operation_logs(self):
        code, data, _ = call("GET", "/api/logs?type=op&limit=100", self.hr)
        self.assertEqual(code, 200)
        rows = data["items"]
        self.assertTrue(any(r["action"] == "CHANGE_STAGE" and r["result"] == "SUCCESS" for r in rows))
        denied = [r for r in rows if r["result"] == "DENIED"]
        self.assertTrue(denied, "应存在拒绝记录")
        self.assertTrue(all(r["operator_id"] and r["created_at"] for r in denied))

    # T05 AI 异常：故障注入 → 降级 → 人工仍可继续，且不覆盖旧成功结果
    def test_05_ai_failure_fallback(self):
        # 先跑一次正常建议，作为「不能被覆盖」的历史结果
        code, first, _ = call("POST", "/api/applications/A006/ai-run", self.hr, {})
        self.assertEqual(code, 200, first)
        self.assertEqual(first["run"]["status"], "SUCCESS")
        call("POST", "/api/admin/fault", self.admin, {"mode": "fail"})
        code, data, _ = call("POST", "/api/applications/A006/ai-run", self.hr, {})
        self.assertEqual(code, 200, data)
        run = data["run"]
        self.assertEqual(run["status"], "FALLBACK")
        self.assertEqual(run["source"], "fault_injected")
        self.assertEqual(run["errorType"], "AI_CALL_FAILED")
        detail = self.app_of("A006")
        self.assertTrue(detail["latestSuccess"], "历史成功建议必须保留")
        self.assertNotEqual(detail["latestSuccess"]["ai_run_id"], run["aiRunId"])
        # 人工通道可用
        code, data, _ = call("POST", "/api/applications/A006/stage", self.hr,
                             {"toStage": "技术初筛", "note": "AI 不可用，人工确认推进"})
        self.assertEqual(code, 200, data)
        call("POST", "/api/admin/fault", self.admin, {"mode": "none"})

    # T06 业务异常：非法跳阶 + 重复提交，数据不变
    def test_06_illegal_transition_and_duplicate(self):
        before = self.app_of("A002")["application"]["currentStage"]
        code, data, _ = call("POST", "/api/applications/A002/stage", self.hr, {"toStage": "人工评估"})
        self.assertEqual(code, 400, data)
        self.assertIn("不允许跳阶", data["message"])
        code, data, _ = call("POST", "/api/applications/A002/stage", self.hr, {"toStage": before})
        self.assertEqual(code, 409, data)
        self.assertEqual(self.app_of("A002")["application"]["currentStage"], before)

    # T07 运行检查 + 重启持久化 + 指标
    def snapshot(self, cookie):
        """重启前快照：业务结果、人工意见、日志内容都要能逐项比。"""
        apps = {}
        for aid in ("A001", "A002", "A003", "A004", "A005", "A006"):
            code, data, _ = call("GET", "/api/applications/" + aid, cookie)
            if code != 200:
                continue
            a = data["application"]
            apps[aid] = {"stage": a["currentStage"], "rejectReason": a.get("rejectReason") or "",
                         "reviews": [[v["ai_run_id"], v["decision"], v.get("comment") or "",
                                      v.get("edited_result") or ""] for v in data["reviews"]]}
        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", cookie)
        entries = [[x["log_id"], x["action"], x["result"], x["target_id"], x.get("reason") or ""] for x in logs["items"]]
        return {"apps": apps, "logCount": len(entries), "logs": entries}

    def test_07_restart_persistence_and_metrics(self):
        before = self.snapshot(self.hr)
        self.server.stop()
        self.server.start()
        hr = self.login("hr01", "hr123456")
        after = self.snapshot(hr)

        # 逐项比：阶段、淘汰原因、人工复核意见与人工修改结果、日志条数与内容
        self.assertEqual(before["apps"], after["apps"], "重启后业务结果或人工意见不一致")
        self.assertEqual(before["logCount"], after["logCount"], "重启后日志条数变化")
        self.assertEqual(before["logs"], after["logs"], "重启后日志内容变化（顺序或字段被改写）")
        code, m, _ = call("GET", "/api/metrics", hr)
        self.assertEqual(code, 200)
        self.assertIn("successRate", m["ai"])
        self.assertIn("adoptRate", m["review"])
        self.assertIn("deniedOps", m["security"])

    # T08 备份与恢复核验
    def test_08_backup_restore(self):
        code, data, _ = call("POST", "/api/admin/backup", self.admin, {})
        self.assertEqual(code, 200, data)
        fname = data["file"]
        code, res, _ = call("POST", "/api/admin/restore-verify", self.admin, {"file": fname})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["integrity"], "ok")
        self.assertTrue(res["matched"], res)
        self.assertEqual(res["restoredCounts"], res["liveCounts"])
        # 不再只比 COUNT(*)：逐表比对关键字段摘要，能发现「行数一样但内容被改」
        checks = {c["table"]: c for c in res.get("fieldChecks", [])}
        self.assertEqual(set(checks), {"applications", "stage_history", "users", "ai_runs",
                                       "ai_reviews", "op_logs", "settings"}, checks)
        for name, c in checks.items():
            self.assertTrue(c["matched"], "%s 关键字段摘要不一致：%s" % (name, c))
            self.assertEqual(c["restoredDigest"], c["liveDigest"], c)
        self.assertEqual(res.get("drift"), [], res.get("drift"))
        # 恢复只允许读备份目录内的文件：路径穿越与任意文件名都必须被拒
        for bad in ("../../data/ats.db", "..\\..\\data\\ats.db", "ats.db", "", "f4_backup_x.db"):
            code, res, _ = call("POST", "/api/admin/restore-verify", self.admin, {"file": bad})
            self.assertIn(code, (400, 404), "非法备份名 %r 应被拒绝，实际 %s %s" % (bad, code, res))

        # 备份被截断/覆盖成非 SQLite 文件是运维真实场景：应给可读 4xx，而不是把连接断掉。
        # 放在成功核验之后，避免这次失败核验写入的日志影响上面 restoredCounts == liveCounts 的断言。
        broken = os.path.join(self.server.backup_dir, "f4_backup_20200101_000000.db")
        with open(broken, "wb") as fh:
            fh.write(b"not a sqlite file" * 8)
        code, data, _ = call("POST", "/api/admin/restore-verify", self.admin,
                             {"file": "f4_backup_20200101_000000.db"})
        self.assertEqual(code, 400, data)
        self.assertEqual(data.get("error"), "BAD_BACKUP", data)

    # T09 隐私：联系方式脱敏、日志无明文手机号、AI 输入不含姓名
    def test_09_privacy(self):
        detail = self.app_of("A002", self.iv)["application"]
        self.assertIn("****", detail["phone"])
        self.assertNotIn("13800138002", json.dumps(detail, ensure_ascii=False))
        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", self.hr)
        blob = json.dumps(logs["items"], ensure_ascii=False)
        self.assertNotIn("13800138002", blob)
        code, runs, _ = call("GET", "/api/logs?type=ai&limit=50", self.hr)
        blob = json.dumps(runs["items"], ensure_ascii=False)
        self.assertNotIn("张三", blob)
        self.assertNotIn("13800138001", blob)

        # 淘汰原因是 HR 手写的自由文本，会显示在看板与详情页：落库时必须脱敏，
        # 面试官读到的也不能是明文（此前只脱敏了日志，业务字段是旁路）
        code, data, _ = call("POST", "/api/applications/A004/reject", self.hr,
                             {"reasonCode": "候选人放弃", "reason": "候选人电话 13800138009 已确认放弃"})
        self.assertEqual(code, 200, data)
        detail = self.app_of("A004", self.iv)["application"]
        self.assertNotIn("13800138009", json.dumps(detail, ensure_ascii=False))
        self.assertIn("****", detail.get("rejectReason") or "")

        # 简历对面试官开放，但必须是「打码后」的：技术内容保留，姓名/手机/邮箱/身份证打码。
        # AI 运行的 input_masked 仍按角色裁掉，避免同一响应里另开一条旁路。
        code, _, _ = call("POST", "/api/applications/A002/ai-run", self.hr, {})
        self.assertEqual(code, 200)
        full = self.app_of("A002", self.iv)
        resume = full["application"]["resumeSummary"]
        self.assertIn("5 年测试经验", resume)          # 技术内容保留，面试官要据此判断
        self.assertIn("138****8002", resume)
        self.assertIn("l***@example.com", resume)
        self.assertNotIn("13800138002", resume)
        self.assertNotIn("lisi@example.com", resume)
        self.assertEqual(full["application"]["idCard"], "110101********1237")
        self.assertNotIn("110101199001011237", json.dumps(full, ensure_ascii=False))
        self.assertTrue(full["aiRuns"], "A002 应存在 AI 运行记录，否则这条断言是空转")
        for run in full["aiRuns"]:
            self.assertNotIn("input_masked", run, run.get("ai_run_id"))
        # HR 侧仍可追溯完整输入（审计需要）
        hr_view = self.app_of("A002", self.hr)
        self.assertIn("13800138002", hr_view["application"]["resumeSummary"])
        self.assertEqual(hr_view["application"]["idCard"], "110101199001011237")
        self.assertTrue(any("input_masked" in r for r in hr_view["aiRuns"]))

    # T12 人工修改：单独保存、与 AI 结果比对差异、重启后仍可查询
    def test_12_edited_result_and_restart(self):
        code, data, _ = call("POST", "/api/applications/A006/ai-run", self.hr, {})
        self.assertEqual(code, 200, data)
        run = data["run"]
        run_id = run["aiRunId"]
        self.assertTrue(run.get("outputType"), run)

        # AI 原始结论必须原样保留，人工修改写到另一个字段
        detail = self.app_of("A006")
        original = next(r for r in detail["aiRuns"] if r["ai_run_id"] == run_id)["output_result"]
        edited = "人工修改版：建议先补接口自动化证据，再安排面试"
        code, data, _ = call("POST", "/api/ai-runs/%s/review" % run_id, self.hr,
                             {"decision": "ADOPT", "comment": "改为先补证据", "editedResult": edited})
        self.assertEqual(code, 200, data)
        self.assertIn("人工修改", data.get("message") or "", data)

        detail = self.app_of("A006")
        rv = next(v for v in detail["reviews"] if v["ai_run_id"] == run_id)
        self.assertEqual(rv["edited_result"], edited)
        diff = json.loads(rv["edited_diff"])
        self.assertTrue(diff["changed"], diff)
        self.assertGreater(diff["added"] + diff["removed"], 0)
        # AI 原始输出未被覆盖
        same = next(r for r in detail["aiRuns"] if r["ai_run_id"] == run_id)["output_result"]
        self.assertEqual(same, original)

        # 重启后仍能查到人工意见与修改结果
        self.server.stop()
        self.server.start()
        hr = self.login("hr01", "hr123456")
        detail = self.app_of("A006", hr)
        rv2 = next(v for v in detail["reviews"] if v["ai_run_id"] == run_id)
        self.assertEqual(rv2["edited_result"], edited)
        self.assertTrue(json.loads(rv2["edited_diff"])["changed"])

    # T11 超长输入：备注/原因/意见超长被拒，边界值放行，超大请求体 413，且数据不被写脏
    def test_11_oversized_input(self):
        # 1) 备注超长（201 字）→ 400，阶段不变、不产生变更日志
        stage_before = self.app_of("A005")["application"]["currentStage"]
        nxt = {"简历待处理": "简历筛选", "简历筛选": "技术初筛", "技术初筛": "面试安排",
               "面试安排": "人工评估"}[stage_before]
        code, data, _ = call("POST", "/api/applications/A005/stage", self.hr,
                             {"toStage": nxt, "note": "测" * 201})
        self.assertEqual(code, 400, data)
        self.assertIn("过长", data["message"])
        self.assertEqual(self.app_of("A005")["application"]["currentStage"], stage_before)

        # 2) 边界值（正好 200 字）→ 200，说明限制是「不大于」而非「小于」
        code, data, _ = call("POST", "/api/applications/A005/stage", self.hr,
                             {"toStage": nxt, "note": "测" * 200})
        self.assertEqual(code, 200, data)
        self.assertEqual(self.app_of("A005")["application"]["currentStage"], nxt)

        # 3) 淘汰原因超长（501 字）→ 400，状态不变（动态挑一个非终态申请，避免依赖用例执行顺序）
        target, stage3 = None, None
        for cand in ("A006", "A004", "A002", "A001", "A003", "A005"):
            st = self.app_of(cand)["application"]["currentStage"]
            if st not in ("已淘汰", "已录用"):
                target, stage3 = cand, st
                break
        self.assertIsNotNone(target, "应存在非终态申请用于超长淘汰原因用例")
        code, data, _ = call("POST", "/api/applications/%s/reject" % target, self.hr,
                             {"reasonCode": "经验不符", "reason": "测" * 501})
        self.assertEqual(code, 400, data)
        self.assertIn("过长", data["message"])
        self.assertEqual(self.app_of(target)["application"]["currentStage"], stage3)

        # 4) 复核意见超长（501 字）→ 400，复核记录数不增加
        code, d, _ = call("POST", "/api/applications/A002/ai-run", self.hr, {})
        self.assertEqual(code, 200, d)
        run_id = d["run"]["aiRunId"]
        reviews_before = len(self.app_of("A002").get("reviews") or [])
        code, data, _ = call("POST", "/api/ai-runs/%s/review" % run_id, self.hr,
                             {"decision": "ADOPT", "comment": "测" * 501})
        self.assertEqual(code, 400, data)
        self.assertEqual(len(self.app_of("A002").get("reviews") or []), reviews_before)

        # 4.1) 人工修改结果超长（501 字）→ 400：与复核意见同属「会落库的自由文本」，上限必须一致
        code, data, _ = call("POST", "/api/ai-runs/%s/review" % run_id, self.hr,
                             {"decision": "ADOPT", "comment": "ok", "editedResult": "改" * 501})
        self.assertEqual(code, 400, data)
        self.assertIn("过长", data["message"])
        self.assertEqual(len(self.app_of("A002").get("reviews") or []), reviews_before)

        # 4.2) 淘汰原因类型超长（21 字）→ 400：原因码同样会拼进 reject_reason 落库
        code, data, _ = call("POST", "/api/applications/%s/reject" % target, self.hr,
                             {"reasonCode": "码" * 21, "reason": "原因类型超长的边界校验"})
        self.assertEqual(code, 400, data)
        self.assertIn("过长", data["message"])
        self.assertEqual(self.app_of(target)["application"]["currentStage"], stage3)

        # 5) 超大请求体（约 80 KB）→ 413，服务仍可用
        big = {"toStage": "面试安排", "note": "x" * 80000}
        code, data, _ = call("POST", "/api/applications/A002/stage", self.hr, big)
        self.assertEqual(code, 413, data)
        self.assertIn("过大", data["message"])
        code, health, _ = call("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(health["status"], "ok")

        # 6) 超长输入不得在日志里落明文长串（只允许正常记录，不写 200+ 字正文）
        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", self.hr)
        blob = json.dumps(logs["items"], ensure_ascii=False)
        self.assertNotIn("测" * 201, blob)

        # 7) 畸形/越界 limit：非数字返回 400（曾因 ValueError 直接断连接），越界值夹紧到 1-200
        code, data, _ = call("GET", "/api/logs?limit=abc", self.hr)
        self.assertEqual(code, 400, data)
        for bad in ("-1", "0", "99999"):
            code, data, _ = call("GET", "/api/logs?limit=" + bad, self.hr)
            self.assertEqual(code, 200, "%s 应被夹紧为合法值，实际 %s %s" % (bad, code, data))
            self.assertLessEqual(len(data["items"]), 200)

    # T10 入参与身份校验：未登录 401、必填缺失 400、不采纳无原因 400
    def test_10_validation_and_auth(self):
        # 健康检查：未登录只回可用性，不暴露库内记录数（否则等于匿名探测业务量）
        code, anon, _ = call("GET", "/api/health")
        self.assertEqual(code, 200, anon)
        self.assertEqual(anon["status"], "ok")
        self.assertNotIn("counts", anon, anon)
        code, authed, _ = call("GET", "/api/health", self.hr)
        self.assertEqual(code, 200, authed)
        self.assertIn("counts", authed, authed)
        self.assertIn("applications", authed["counts"])

        code, _, _ = call("GET", "/api/applications")
        self.assertEqual(code, 401)
        code, data, _ = call("POST", "/api/applications/A001/reject", self.hr, {"reasonCode": "经验不符", "reason": ""})
        self.assertEqual(code, 400, data)
        code, runs, _ = call("GET", "/api/logs?type=ai&limit=5", self.hr)
        run_id = runs["items"][0]["ai_run_id"]
        code, data, _ = call("POST", "/api/ai-runs/%s/review" % run_id, self.hr,
                             {"decision": "REJECT", "comment": ""})
        self.assertIn(code, (400, 409), data)

        # 入参类型错误（数字、数组、对象）不得把请求打断：要么按缺省值处理，要么给 4xx。
        # 这类请求此前会抛 TypeError，客户端只看到空响应、拿不到任何状态码。
        for bad in ({"toStage": "简历筛选", "note": 12345},
                    {"toStage": ["简历筛选"], "note": {"x": 1}}):
            code, data, _ = call("POST", "/api/applications/A001/stage", self.hr, bad)
            self.assertIn(code, (200, 400, 409), data)
        code, data, _ = call("POST", "/api/applications/A001/reject", self.hr,
                             {"reasonCode": 999, "reason": [1, 2, 3]})
        self.assertEqual(code, 400, data)
        code, data, _ = call("POST", "/api/admin/fault", self.admin, {"mode": 1})
        self.assertIn(code, (200, 400), data)

        # 登录是唯一一条未登录即可触发的写路径：无限制可被低成本爆破，
        # 且每次失败写一行 op_logs，匿名就能把审计日志灌大
        codes = [call("POST", "/api/login", None,
                      {"username": "attacker", "password": "wrong-%d" % i})[0] for i in range(11)]
        self.assertEqual(codes[:10], [401] * 10, codes)
        self.assertEqual(codes[10], 429, codes)
        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", self.hr)
        fails = [x for x in logs["items"] if x["action"] == "LOGIN" and x["target_id"] == "attacker"]
        self.assertLessEqual(len(fails), 3, "同一窗口内失败日志应只记首条与触发限流那一条，实际 %d 条" % len(fails))


    # T13 新增候选人：列表数据必须有录入入口，新增后可在列表与详情查到
    def test_13_create_application(self):
        code, before, _ = call("GET", "/api/applications", self.hr)
        self.assertEqual(code, 200, before)
        total_before = before["total"]

        body = {
            "candidateName": "周九",
            "phone": "13900139999",
            "email": "zhou9@example.com",
            "idCard": "110101199003074565",
            "resumeSummary": "5 年功能测试经验，熟悉接口测试与 Python 自动化，维护过 pytest 用例库。",
            "notes": "内推",
        }
        code, data, _ = call("POST", "/api/applications", self.hr, body)
        self.assertEqual(code, 200, data)
        self.assertTrue(data.get("id"), data)
        app_id = data["id"]

        code, after, _ = call("GET", "/api/applications", self.hr)
        self.assertEqual(code, 200, after)
        self.assertEqual(after["total"], total_before + 1, after)
        ids = [x["id"] for x in after["items"]]
        self.assertIn(app_id, ids)

        detail = self.app_of(app_id)
        self.assertEqual(detail["application"]["currentStage"], "简历待处理")
        self.assertEqual(detail["application"]["candidateName"], "周九")
        self.assertEqual(detail["application"]["idCard"], "110101199003074565")
        self.assertTrue(detail["application"]["owner"].startswith("HR-"), detail["application"])

        # 新增必须留痕：CREATE 日志、对象 ID、操作人一致
        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", self.hr)
        created = [x for x in logs["items"] if x["action"] == "CREATE" and x["target_id"] == app_id]
        self.assertEqual(len(created), 1, logs["items"][:5])
        self.assertEqual(created[0]["result"], "SUCCESS")

    # T14 新增候选人：角色越权、字段校验与重复投递
    def test_14_create_application_validation(self):
        code, before, _ = call("GET", "/api/applications", self.hr)
        total_before = before["total"]
        body = {"candidateName": "吴十", "phone": "13900139998",
                "resumeSummary": "3 年接口测试经验，熟悉 postman 与 python 脚本。"}

        # 面试官、管理员都没有录入权限：接口层直接 403，不写业务数据
        for cookie in (self.iv, self.admin):
            code, data, _ = call("POST", "/api/applications", cookie, body)
            self.assertEqual(code, 403, data)

        bad_cases = [
            ({"candidateName": "", "phone": "13900139998", "resumeSummary": "一二三四五六七八九十"}, "姓名为空"),
            ({"candidateName": "吴十", "phone": "123", "resumeSummary": "一二三四五六七八九十"}, "手机号格式"),
            ({"candidateName": "吴十", "phone": "13900139998", "resumeSummary": "太短"}, "简历摘要过短"),
            ({"candidateName": "吴" * 21, "phone": "13900139998", "resumeSummary": "一二三四五六七八九十"}, "姓名过长"),
            ({"candidateName": "吴十", "phone": "13900139998", "resumeSummary": "测" * 2001}, "简历过长"),
            ({"candidateName": "吴十", "phone": "13900139998", "idCard": "110101199001011234",
              "resumeSummary": "一二三四五六七八九十"}, "身份证校验位错误"),
        ]
        for payload, label in bad_cases:
            code, data, _ = call("POST", "/api/applications", self.hr, payload)
            self.assertEqual(code, 400, "%s 应返回 400，实际 %s %s" % (label, code, data))

        # 同一手机号重复投递：返 409，且不新增记录
        code, data, _ = call("POST", "/api/applications", self.hr, body)
        self.assertEqual(code, 200, data)
        code, dup, _ = call("POST", "/api/applications", self.hr, body)
        self.assertEqual(code, 409, dup)

        code, after, _ = call("GET", "/api/applications", self.hr)
        self.assertEqual(after["total"], total_before + 1, after)

    # T15 面试评估：面试官对自己负责的申请提交意见，写入 eval_result 并留日志
    def test_15_interviewer_evaluate(self):
        before = self.app_of("A002", self.iv)["application"]
        stage_before = before["currentStage"]
        comment = "技术深度符合预期，支付链路排查经验扎实；建议进入下一轮。"
        code, data, _ = call("POST", "/api/applications/A002/evaluate", self.iv, {"comment": comment})
        self.assertEqual(code, 200, data)

        # 面试官自己能看到，HR 也能看到同一条（同一字段，不是两份数据）
        iv_view = self.app_of("A002", self.iv)["application"]
        hr_view = self.app_of("A002", self.hr)["application"]
        self.assertEqual(iv_view["evalResult"], comment)
        self.assertEqual(hr_view["evalResult"], comment)
        # 评估不改变阶段
        self.assertEqual(hr_view["currentStage"], stage_before)

        code, logs, _ = call("GET", "/api/logs?type=op&limit=200", self.hr)
        rows = [x for x in logs["items"] if x["action"] == "EVALUATE" and x["target_id"] == "A002"]
        self.assertTrue(rows, logs["items"][:5])
        self.assertEqual(rows[0]["result"], "SUCCESS")

    # T16 面试评估的边界：非本人对象 403、HR/管理员无权限、过短过长 400
    def test_16_evaluate_permission_and_validation(self):
        # A001 未分配给面试官
        code, data, _ = call("POST", "/api/applications/A001/evaluate", self.iv, {"comment": "越权评估测试"})
        self.assertEqual(code, 403, data)
        # HR 与管理员都没有评估权限（HR 只读结果）
        for cookie in (self.hr, self.admin):
            code, data, _ = call("POST", "/api/applications/A002/evaluate", cookie, {"comment": "越权评估测试"})
            self.assertEqual(code, 403, data)
        # 过短 / 过长
        code, data, _ = call("POST", "/api/applications/A002/evaluate", self.iv, {"comment": "太短"})
        self.assertEqual(code, 400, data)
        code, data, _ = call("POST", "/api/applications/A002/evaluate", self.iv, {"comment": "测" * 501})
        self.assertEqual(code, 400, data)

    # T17 AI 运行记录按角色白名单裁剪；健康检查计数只给 HR/ADMIN
    def test_17_ai_view_whitelist_and_health_counts(self):
        code, data, _ = call("POST", "/api/applications/A002/ai-run", self.hr, {})
        self.assertEqual(code, 200, data)

        # 面试官：能看建议本身，但拿不到模型原文/归一化/降级原文
        detail = self.app_of("A002", self.iv)
        self.assertTrue(detail["aiRuns"], "应有 AI 运行记录")
        for run in detail["aiRuns"]:
            self.assertIn("output_result", run)
            for k in ("raw_output", "normalized_output", "fallback_output", "input_masked"):
                self.assertNotIn(k, run, run.get("ai_run_id"))

        # 管理员：通过日志接口看运行记录，只应拿到元数据
        code, runs, _ = call("GET", "/api/logs?type=ai&limit=20", self.admin)
        self.assertEqual(code, 200, runs)
        self.assertTrue(runs["items"])
        for run in runs["items"]:
            for k in ("raw_output", "normalized_output", "fallback_output", "input_masked", "output_result"):
                self.assertNotIn(k, run, run.get("ai_run_id"))

        # 健康检查计数：面试官不返回，HR 返回
        code, h_iv, _ = call("GET", "/api/health", self.iv)
        self.assertEqual(code, 200, h_iv)
        self.assertNotIn("counts", h_iv)
        code, h_hr, _ = call("GET", "/api/health", self.hr)
        self.assertEqual(code, 200, h_hr)
        self.assertIn("counts", h_hr)

    # T18 坏 JSON 分类不依赖故障注入；FALLBACK 有输出也计入待复核积压
    def test_18_badjson_classification_and_fallback_pending(self):
        code, before, _ = call("GET", "/api/metrics", self.hr)
        self.assertEqual(code, 200, before)
        pending_before = before["review"]["pending"]

        code, _, _ = call("POST", "/api/admin/fault", self.admin, {"mode": "badjson"})
        self.assertEqual(code, 200)
        try:
            code, data, _ = call("POST", "/api/applications/A005/ai-run", self.hr, {})
            self.assertEqual(code, 200, data)
            run = data["run"]
            self.assertEqual(run["status"], "FALLBACK")
            self.assertEqual(run["errorType"], "AI_OUTPUT_INVALID")
            self.assertEqual(run["issueType"], "AI_OUTPUT_INVALID")
            self.assertTrue(run.get("result"), "降级应有兜底建议")
        finally:
            call("POST", "/api/admin/fault", self.admin, {"mode": "none"})

        code, after, _ = call("GET", "/api/metrics", self.hr)
        self.assertEqual(code, 200, after)
        self.assertGreaterEqual(after["review"]["pending"], pending_before + 1)

        # 操作日志的 result 必须与 AI 实际状态一致，不能一律 SUCCESS
        code, logs, _ = call("GET", "/api/logs?type=op&limit=50", self.hr)
        rows = [x for x in logs["items"] if x["action"] == "RUN_AI" and x["target_id"] == "A005"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["result"], "FAILED")

    # T19 淘汰原因类型必须是服务端枚举
    def test_19_reject_code_enum(self):
        code, data, _ = call("POST", "/api/applications/A003/reject", self.hr,
                             {"reasonCode": "随便写的类型", "reason": "测试枚举校验"})
        self.assertEqual(code, 400, data)
        code, data, _ = call("POST", "/api/applications/A003/reject", self.hr,
                             {"reasonCode": "经验不符", "reason": "测试合法枚举"})
        self.assertIn(code, (200, 409), data)

    # T20 恢复核验覆盖 7 张表 + 4 项可用性探针；并发核验互不干扰
    def test_20_restore_verify_coverage_and_concurrency(self):
        code, data, _ = call("POST", "/api/admin/backup", self.admin, {})
        self.assertEqual(code, 200, data)
        fname = data["file"]

        results, lock, barrier = [], threading.Lock(), threading.Barrier(2)

        def worker():
            barrier.wait()
            c, r, _ = call("POST", "/api/admin/restore-verify", self.admin, {"file": fname})
            with lock:
                results.append((c, r))

        ts = [threading.Thread(target=worker) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

        self.assertEqual(len(results), 2, results)
        for c, r in results:
            self.assertEqual(c, 200, r)
            self.assertTrue(r["matched"], r)
            self.assertEqual(r["integrity"], "ok")
            self.assertEqual(len(r["verifiedTables"]), 7, r["verifiedTables"])
            self.assertEqual({p["name"] for p in r["probes"]}, {"login", "application", "review", "settings"})
            self.assertTrue(all(p["ok"] for p in r["probes"]), r["probes"])
        # 两份核验都必须给出独立路径，且跑完不留临时目录
        self.assertNotEqual(results[0][1]["restorePath"], results[1][1]["restorePath"])
        leftovers = [d for d in os.listdir(self.server.backup_dir) if d.startswith("restore_")]
        self.assertEqual(leftovers, [], "核验后残留临时目录：%s" % leftovers)

    # T21 健康检查：正常库 200/ready、实例标识可核对；空库缺表必须判为不健康
    def test_21_health_readiness_and_instance(self):
        code, h, _ = call("GET", "/api/health")
        self.assertEqual(code, 200, h)
        self.assertEqual(h["status"], "ok")
        self.assertTrue(h["ready"], h)
        self.assertEqual(h["missingTables"], [])
        expect = hashlib.sha256(os.path.abspath(self.server.db_path).encode("utf-8")).hexdigest()[:8]
        self.assertEqual(h["instance"], expect, h)

        # 空库：SQLite 会为空文件建库、integrity_check 也是 ok，但业务表不存在，
        # 这种库连登录都做不了，不能被判成健康。
        empty = os.path.join(self.tmp, "empty.db")
        open(empty, "wb").close()
        env = dict(os.environ)
        env["ATS_DB_PATH"] = empty
        env["ATS_BACKUP_DIR"] = self.server.backup_dir
        env["ATS_CONFIG"] = os.path.join(self.tmp, "config.test.json")
        out = subprocess.check_output(
            [PY, "-c", "import json,server;print(json.dumps(server.db_health()))"],
            cwd=BASE, env=env, timeout=30)
        ok, missing = json.loads(out.decode().strip().splitlines()[-1])
        self.assertEqual(ok, "missing_tables", (ok, missing))
        self.assertIn("applications", missing)
        self.assertIn("users", missing)

    # T22 指标口径：时间窗按数据源分别给出；小时桶带日期、按时间升序且不跨天合并
    def test_22_metrics_window_and_hour_bucket(self):
        code, _, _ = call("POST", "/api/applications/A005/ai-run", self.hr, {})
        self.assertIn(code, (200, 409))
        code, m, _ = call("GET", "/api/metrics", self.hr)
        self.assertEqual(code, 200, m)
        self.assertEqual(set(m["window"]["sources"]), {"ai_runs", "ai_reviews", "op_logs"})
        self.assertTrue(m["trend"]["byHour"], m["trend"])
        buckets = [x["bucket"] for x in m["trend"]["byHour"]]
        for b in buckets:
            self.assertRegex(b, r"^\d{4}-\d{2}-\d{2} \d{2}$", b)
        self.assertEqual(buckets, sorted(buckets), buckets)
        self.assertEqual(len(buckets), len(set(buckets)), buckets)
        for x in m["trend"]["byHour"]:
            self.assertEqual(x["hour"], x["bucket"].split(" ")[1], x)


if __name__ == "__main__":
    unittest.main(verbosity=2)
