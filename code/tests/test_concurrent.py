#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
F4 选做 4：小规模并发与重复操作验证
============================================================
运行：python tests/test_concurrent.py
说明：
- 用临时库 + 自动分配的空闲端口启动被测服务，不污染演示库；
- 用 threading.Barrier 让所有请求在同一瞬间发射，制造真实竞争；
- 覆盖：同一申请并发推进、同一 AI 运行并发复核、同一申请并发运行 AI、
         重复提交相同目标阶段（幂等）；
- 最后核对「实际业务变更次数」与「审计日志条数」是否一致。
- 本脚本验证的是单机小规模并发下的正确性，**不是**高并发承载能力证明。
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port():
    """向系统要一个当前空闲的端口：固定 8012 时，本机已有服务占着也会「启动成功」，
    测试实际打到了别人的进程上，结果不可信。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


PORT = int(os.environ.get("F4_CONC_PORT", "0")) or _free_port()
ROOT = "http://127.0.0.1:%d" % PORT
PY = sys.executable

CONCURRENCY = 8          # 同一申请并发推进的请求数
_note = []


def log(line=""):
    _note.append(line)
    print(line)


def call(method, path, cookie=None, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(ROOT + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, resp.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload, exc.headers.get("Set-Cookie", "")


class Server:
    def __init__(self, db_path, backup_dir):
        self.db_path, self.backup_dir, self.proc = db_path, backup_dir, None

    def start(self):
        env = dict(os.environ)
        env["F4_DB_PATH"] = self.db_path
        env["F4_BACKUP_DIR"] = self.backup_dir
        env["F4_PORT"] = str(PORT)
        # 同 test_api：用临时配置隔离本机 config.json 的真实模型密钥，保证离线可重复
        cfg_path = os.path.join(os.path.dirname(self.db_path), "config.test.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"ai": {"apiKey": "", "baseUrl": "", "model": "", "timeout": 3}}, fh)
        env["F4_CONFIG"] = cfg_path
        for k in ("F4_AI_API_KEY", "F4_AI_BASE_URL", "F4_AI_MODEL", "F4_AI_TIMEOUT"):
            env.pop(k, None)
        self.proc = subprocess.Popen([PY, os.path.join(BASE, "server.py")], cwd=BASE, env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 期望的实例标识：由临时库绝对路径算出，与服务端 INSTANCE_ID 同算法。
        # 只认「本轮进程 + 本轮临时库」的健康响应，避免误连端口上已有服务。
        expect = hashlib.sha256(os.path.abspath(self.db_path).encode("utf-8")).hexdigest()[:8]
        for _ in range(80):
            if self.proc.poll() is not None:
                raise RuntimeError("服务进程已退出（exit=%s），请检查端口或依赖" % self.proc.returncode)
            try:
                code, data, _ = call("GET", "/api/health")
                if code == 200 and data.get("status") == "ok" and data.get("instance") == expect:
                    return
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError("服务启动超时（端口 %d，期望实例 %s）" % (PORT, expect))

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


def burst(n, method, path, cookie, body):
    """n 个线程在 barrier 上对齐后同时发出同一请求，返回 [(状态码, message)]。"""
    out, lock, barrier = [], threading.Lock(), threading.Barrier(n)

    def worker():
        barrier.wait()
        code, data, _ = call(method, path, cookie, body)
        with lock:
            out.append((code, data.get("message", "")))

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class F4ConcurrentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="f4conc_")
        cls.backups = os.path.join(cls.tmp, "backups")
        os.makedirs(cls.backups, exist_ok=True)
        cls.server = Server(os.path.join(cls.tmp, "f4_conc.db"), cls.backups)
        cls.server.start()
        cls.hr = cls.login("hr01", "hr123456")
        cls.admin = cls.login("admin", "admin123456")
        log("=" * 74)
        log("F4 小规模并发与重复操作验证")
        log("被测服务：单进程 ThreadingHTTPServer + SQLite(WAL)，端口由系统动态分配（本轮 %d）" % PORT)
        log("并发方式：threading.Barrier 对齐后同时发射（本机 Windows，非压测环境）")
        log("并发度：%d 请求/场景" % CONCURRENCY)
        log("=" * 74)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "并发验证结果.txt")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("\n".join(_note) + "\n")
        print("\n结果已写入：%s" % out)

    @classmethod
    def login(cls, u, p):
        code, data, cookie = call("POST", "/api/login", body={"username": u, "password": p})
        assert code == 200, data
        return cookie.split(";")[0]

    def app_of(self, app_id):
        code, data, _ = call("GET", "/api/applications/" + app_id, self.hr)
        self.assertEqual(code, 200, data)
        return data

    def count_logs(self, action, result="SUCCESS", target=None):
        code, data, _ = call("GET", "/api/logs?type=op&limit=300", self.hr)
        self.assertEqual(code, 200)
        rows = [r for r in data["items"] if r["action"] == action and r["result"] == result]
        if target:
            rows = [r for r in rows if r["target_id"] == target]
        return len(rows)

    # ------------------------------------------------------------------
    # 场景 A：同一申请并发推进（竞争最激烈）
    # ------------------------------------------------------------------
    def test_a_concurrent_advance_single_winner(self):
        app_id = "A005"
        before = self.app_of(app_id)["application"]["currentStage"]
        nxt = {"简历待处理": "简历筛选", "简历筛选": "技术初筛",
               "技术初筛": "面试安排", "面试安排": "人工评估"}[before]
        logs_before = self.count_logs("CHANGE_STAGE", "SUCCESS", app_id)

        res = burst(CONCURRENCY, "POST", "/api/applications/%s/stage" % app_id, self.hr,
                    {"toStage": nxt, "note": "并发推进验证"})
        codes = [c for c, _ in res]
        after = self.app_of(app_id)["application"]["currentStage"]
        logs_after = self.count_logs("CHANGE_STAGE", "SUCCESS", app_id)

        log("")
        log("[场景 A] 同一申请并发推进：%d 个请求同时推进 %s「%s」→「%s」" % (CONCURRENCY, app_id, before, nxt))
        log("  状态码分布：%s" % _dist(codes))
        log("  最终阶段：%s（期望：只前进一步 = %s）" % (after, nxt))
        log("  写成功的 CHANGE_STAGE 日志：%d → %d（期望只增加 1 条）" % (logs_before, logs_after))

        self.assertEqual(codes.count(200), 1, "并发推进应只有 1 个请求成功，实际 %d 个" % codes.count(200))
        self.assertEqual(after, nxt, "阶段只能前进一步")
        self.assertEqual(logs_after - logs_before, 1, "成功日志条数必须与实际变更次数一致（1 条）")

    # ------------------------------------------------------------------
    # 场景 B：同一条 AI 运行并发复核（防重复写入）
    # ------------------------------------------------------------------
    def test_b_concurrent_review_single_winner(self):
        code, d, _ = call("POST", "/api/applications/A001/ai-run", self.hr, {})
        self.assertEqual(code, 200, d)
        run_id = d["run"]["aiRunId"]

        res = burst(CONCURRENCY, "POST", "/api/ai-runs/%s/review" % run_id, self.hr,
                    {"decision": "ADOPT", "comment": "并发复核验证"})
        codes = [c for c, _ in res]
        reviews = self.app_of("A001").get("reviews") or []

        log("")
        log("[场景 B] 同一条 AI 运行并发复核：%d 个请求同时提交 ADOPT" % CONCURRENCY)
        log("  状态码分布：%s" % _dist(codes))
        log("  该申请复核记录数：%d（期望 1 条，不得重复写入）" % len(reviews))

        self.assertEqual(codes.count(200), 1, "并发复核应只有 1 个成功")
        self.assertEqual(len(reviews), 1, "同一运行同一人只能有一条复核记录")

    # ------------------------------------------------------------------
    # 场景 C：同一申请并发运行 AI（日志与记录不得丢失）
    # ------------------------------------------------------------------
    def test_c_concurrent_ai_runs_no_loss(self):
        app_id = "A006"
        code, before_runs, _ = call("GET", "/api/logs?type=ai&limit=100", self.hr)
        self.assertEqual(code, 200)
        runs_before = len([r for r in before_runs["items"] if r["target_id"] == app_id])

        res = burst(CONCURRENCY, "POST", "/api/applications/%s/ai-run" % app_id, self.hr, {})
        codes = [c for c, _ in res]
        code, after_runs, _ = call("GET", "/api/logs?type=ai&limit=200", self.hr)
        runs_after = len([r for r in after_runs["items"] if r["target_id"] == app_id])

        log("")
        log("[场景 C] 同一申请并发运行 AI：%d 个请求同时触发" % CONCURRENCY)
        log("  状态码分布：%s" % _dist(codes))
        log("  该申请 ai_runs 记录：%d → %d（期望 +%d，一次不少）" % (runs_before, runs_after, CONCURRENCY))

        self.assertEqual(codes.count(200), CONCURRENCY, "并发运行 AI 应全部成功")
        self.assertEqual(runs_after - runs_before, CONCURRENCY, "每次运行都必须独立落库，不得丢失")

    # ------------------------------------------------------------------
    # 场景 D：重复提交相同目标阶段（幂等）
    # ------------------------------------------------------------------
    def test_d_duplicate_submit_idempotent(self):
        app_id = "A002"
        cur = self.app_of(app_id)["application"]["currentStage"]
        logs_before = self.count_logs("CHANGE_STAGE", "SUCCESS", app_id)

        res = burst(4, "POST", "/api/applications/%s/stage" % app_id, self.hr, {"toStage": cur})
        codes = [c for c, _ in res]
        after = self.app_of(app_id)["application"]["currentStage"]
        logs_after = self.count_logs("CHANGE_STAGE", "SUCCESS", app_id)

        log("")
        log("[场景 D] 重复提交相同目标阶段：4 个请求同时提交「%s」" % cur)
        log("  状态码分布：%s" % _dist(codes))
        log("  阶段是否变化：%s；成功日志：%d → %d" % (after == cur, logs_before, logs_after))

        self.assertEqual(codes.count(200), 0, "重复提交不应成功")
        self.assertEqual(after, cur, "阶段不应被重复提交改变")
        self.assertEqual(logs_after, logs_before, "重复提交不应产生成功日志")

    # ------------------------------------------------------------------
    # 场景 E：并发后一致性总核对
    # ------------------------------------------------------------------
    def test_e_zz_consistency_summary(self):
        # 记录数只对已登录用户返回（未登录只给可用性），这里带 HR 会话读完整健康信息
        code, health, _ = call("GET", "/api/health", self.hr)
        self.assertEqual(code, 200)
        self.assertIn("counts", health, health)
        code, m, _ = call("GET", "/api/metrics", self.hr)
        self.assertEqual(code, 200)
        code, logs, _ = call("GET", "/api/logs?type=op&limit=300", self.hr)
        change_ok = len([r for r in logs["items"]
                         if r["action"] == "CHANGE_STAGE" and r["result"] == "SUCCESS"])

        log("")
        log("[场景 E] 并发结束后一致性核对")
        log("  健康检查：%s，库完整性 %s" % (health["status"], health["db"]))
        log("  op_logs=%d，ai_runs=%d，ai_reviews=%d"
            % (health["counts"]["op_logs"], health["counts"]["ai_runs"], health["counts"]["ai_reviews"]))
        log("  CHANGE_STAGE 成功日志总数：%d" % change_ok)
        log("  AI 成功率：%.1f%%（成功 %d / 共 %d）"
            % (m["ai"]["successRate"], m["ai"]["success"], m["ai"]["total"]))
        log("  告警：触发 %d 项（严重 %d / 预警 %d）"
            % (m["alertSummary"]["triggered"], m["alertSummary"]["critical"], m["alertSummary"]["warn"]))
        log("")
        log("说明：以上为单机小规模并发（%d 并发）下的正确性验证，用于证明" % CONCURRENCY)
        log("      「不会重复写入、不会丢日志、不会越过状态机」，不作为高并发承载能力证明。")

        self.assertEqual(health["db"], "ok", "并发后数据库必须仍然完整")


def _dist(codes):
    from collections import Counter
    c = Counter(codes)
    return "，".join("%d×%d" % (k, v) for k, v in sorted(c.items()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
