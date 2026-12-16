#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
F4 · ATS 招聘单点模块「生产级交付」演示服务
============================================================
零第三方依赖：Python 3.9+ 标准库（http.server + sqlite3 + urllib）。

设计目标（对应 F4 五项必做）：
1. 服务端鉴权：登录签发会话 token，角色从数据库读取，绝不信任前端传入的角色；
2. 对象范围：面试官只能看分配给自己的申请，且联系方式脱敏；
3. 状态机：只允许推进到「下一个阶段」，跳阶/重复提交/终态操作一律拒绝且不改数据；
4. 可追溯：关键业务操作（含拒绝）落 op_logs，AI 每次运行落 ai_runs，人工复核单独存 ai_reviews；
5. 可兜底：AI 故障注入（失败/超时/坏 JSON/字段缺失）→ 降级为本地规则建议，保留人工通道；
6. 可运行：SQLite 单文件持久化，重启不丢；提供备份与「恢复到独立副本」核验。

启动：python server.py        访问：http://127.0.0.1:8088
"""

import base64
import difflib
import hashlib
import json
import math
import os
import random
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
WEB_DIR = os.path.join(BASE_DIR, "web")
BACKUP_DIR = os.environ.get("F4_BACKUP_DIR") or os.path.join(BASE_DIR, "backups")
DB_PATH = os.environ.get("F4_DB_PATH") or os.path.join(DATA_DIR, "f4.db")
SEED_PATH = os.path.join(DATA_DIR, "seed.json")
CONFIG_PATH = os.environ.get("F4_CONFIG") or os.path.join(BASE_DIR, "config.json")

# 静态资源类型映射：只有 index.html 一个文件时无所谓，但放进图片/字体就会错标
STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

STAGES = ["简历待处理", "简历筛选", "技术初筛", "面试安排", "人工评估", "已录用"]
TERMINAL = {"已淘汰", "已录用"}
SLA_WORKDAYS = {"简历待处理": 1, "简历筛选": 3, "技术初筛": 3, "面试安排": 2, "人工评估": 5}
PROMPT_VERSION = "f4-v1.3"
APP_VERSION = "F4-2.2"

# 登录失败限流：唯一一条「未授权即可触发」的写路径，必须自己设上限。
# 同一 (IP, 账号) 5 分钟内失败 10 次后返回 429；窗口内只写首条与触发限流那一条审计日志，
# 既保留「有人在试密码」的证据，又不让攻击者把 op_logs 灌大。
LOGIN_WINDOW_MS = 5 * 60 * 1000
LOGIN_MAX_FAILS = 10
_LOGIN_FAILS = {}
_DENIED_MARKS = {}
_THROTTLE_LOCK = threading.Lock()
_THROTTLE_MAX_KEYS = 500
# 健康检查的完整性校验结果缓存：PRAGMA integrity_check 随库大小线性增长，
# 匿名可调用等于给了个免费的放大点，30 秒内的重复请求直接复用结果。
_HEALTH_CACHE = {"ts": 0, "ok": "ok", "missing": []}
_HEALTH_TTL_MS = 30 * 1000

# 健康检查必须确认「业务表真的存在」：SQLite 连接不存在的文件会顺手建一个空库，
# 空库的 PRAGMA integrity_check 也是 ok，但这样的库连登录都做不了。
HEALTH_REQUIRED_TABLES = ("users", "sessions", "applications", "stage_history",
                          "ai_runs", "ai_reviews", "op_logs", "settings")
# 实例标识：并发测试用它确认「健康响应来自本轮启动的进程和本轮临时库」，
# 而不是端口上别人的服务。只暴露 8 位摘要，不含路径。
INSTANCE_ID = hashlib.sha256(os.path.abspath(DB_PATH).encode("utf-8")).hexdigest()[:8]

# 入参防护上限：超长输入直接拒绝，不写库、不进日志正文，避免撑爆日志与页面。
# 约束按「所有会落库的自由文本」逐个覆盖，而不是只覆盖最显眼的三个：
# 原因码与人工修改结果此前没有上限，实测 3000/5000 字可直接入库。
MAX_BODY_BYTES = 64 * 1024   # 单次请求体上限 64 KB
MAX_NOTE_LEN = 200           # 阶段推进备注
MAX_CODE_LEN = 20            # 淘汰原因类型（选项：经验不符/技能不匹配/岗位已招满/候选人放弃/其他）
MAX_REASON_LEN = 500         # 淘汰原因说明
REJECT_CODES = {"经验不符", "技能不匹配", "岗位已招满", "候选人放弃", "其他"}
MAX_COMMENT_LEN = 500        # 人工复核意见
MAX_EDITED_LEN = 500         # 人工修改后的 AI 结果
MAX_EVAL_LEN = 500           # 面试官评估意见

# 新增候选人：列表数据必须有录入入口，否则「看板」只是种子数据的展示页。
# 字段限制与前端表单保持一致，服务端为准。
MAX_NAME_LEN = 20
MAX_RESUME_LEN = 2000
PHONE_FULL_RE = re.compile(r"^1[3-9]\d{9}$")
EMAIL_FULL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# 会话有效期：与 Cookie 的 Max-Age 保持一致。Cookie 只能约束浏览器，
# 服务端必须自己判定，否则旧 token 用 curl 可无限重放。
SESSION_TTL_MS = 8 * 3600 * 1000
# 同一人重复打开同一申请时，浏览日志在该窗口内只记一条，避免 op_logs 被点开动作刷屏
VIEW_DEDUP_MS = 5 * 60 * 1000

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8088,   # 交付包不含 config.json，这里必须与 README/报告写的端口一致
    "ai": {
        "baseUrl": "",
        "model": "",
        # 交付包不带 config.json 时走这里：推理型模型单次约 30s，默认留 2 倍余量
        "timeout": 60,
        "fallbackToRules": True,
        "promptVersion": PROMPT_VERSION,
    },
}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
# 交付证据复现：设置 F4_NOW_MS 可把「当前时间」冻结在指定毫秒，用于按同一时点
# 重新导出指标与截图；正常启动不设该变量，行为与系统时钟一致。
_FAKE_NOW_MS = int(os.environ.get("F4_NOW_MS", "0") or 0)


def now_ms():
    return _FAKE_NOW_MS or int(time.time() * 1000)


def ts_text(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            user_cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
            for k, v in user_cfg.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as exc:  # 配置坏了也要能起来
            print("[warn] config.json 解析失败，使用默认配置：%s" % exc)
    # 密钥与模型配置支持环境变量覆盖（便于 CI / 演示机切换），密钥不落库、不写日志、不回显
    # 优先级：环境变量 > config.json 的 ai.apiKey；都为空则走本地规则引擎（mock），保证离线可演示
    cfg["ai"]["apiKey"] = os.environ.get("F4_AI_API_KEY") or cfg["ai"].get("apiKey", "")
    if os.environ.get("F4_AI_BASE_URL"):
        cfg["ai"]["baseUrl"] = os.environ["F4_AI_BASE_URL"]
    if os.environ.get("F4_AI_MODEL"):
        cfg["ai"]["model"] = os.environ["F4_AI_MODEL"]
    if os.environ.get("F4_AI_TIMEOUT"):
        cfg["ai"]["timeout"] = int(os.environ["F4_AI_TIMEOUT"])
    return cfg


_CFG_CACHE = {"mtime": None, "cfg": None}


def current_cfg():
    """按 config.json 的修改时间做轻量热加载：改完密钥/阈值不必重启服务。
    文件未变时直接返回缓存，不产生额外磁盘读取压力。"""
    try:
        mt = os.path.getmtime(CONFIG_PATH) if os.path.exists(CONFIG_PATH) else 0
    except OSError:
        mt = 0
    if _CFG_CACHE["cfg"] is None or mt != _CFG_CACHE["mtime"]:
        _CFG_CACHE["cfg"] = load_config()
        _CFG_CACHE["mtime"] = mt
    return _CFG_CACHE["cfg"]


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password, salt):
    return sha256("%s::%s" % (salt, password))


# --------------------------------------------------------------------------
# 隐私：脱敏
# --------------------------------------------------------------------------
PHONE_RE = re.compile(r"1[3-9]\d{9}")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def mask_phone(phone):
    if not phone or len(phone) < 7:
        return phone or ""
    return phone[:3] + "****" + phone[-4:]


def mask_email(email):
    if not email or "@" not in email:
        return email or ""
    name, _, domain = email.partition("@")
    keep = name[:1] if name else ""
    return "%s***@%s" % (keep, domain)


ID_RE = re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)")


def mask_id(m):
    return m.group(1) + "********" + m.group(2)


ID_WEIGHTS = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
ID_CHECK = "10X98765432"


def valid_id_card(s):
    """18 位身份证：格式 + GB 11643 校验位，避免把随手编的号码写进库。"""
    s = (s or "").strip().upper()
    if not re.fullmatch(r"\d{17}[\dX]", s):
        return False
    total = sum(int(s[i]) * ID_WEIGHTS[i] for i in range(17))
    return ID_CHECK[total % 11] == s[17]


def mask_id_str(s):
    s = (s or "").strip()
    return (s[:6] + "********" + s[-4:]) if len(s) >= 10 else s


def mask_text(text):
    """用于日志、AI 输入与简历：把手机号、邮箱、身份证号统一替换掉。"""
    if not text:
        return ""
    # 身份证必须先处理：18 位里含「1[3-9]+9 位」的子串，先跑手机号会被截成
    # 110101199****11234 这种半截结果。先按 6+8+4 打码，手机号规则就不会再命中。
    text = ID_RE.sub(mask_id, str(text))
    text = PHONE_RE.sub(lambda m: mask_phone(m.group(0)), text)
    text = EMAIL_RE.sub(lambda m: mask_email(m.group(0)), text)
    return text


def mask_resume(text, name=""):
    """面试官看到的简历：技术内容保留，姓名/手机/邮箱/身份证打码。

    注意边界：这是「模式化脱敏」，不是匿名化——公司名、学校、项目细节仍可能
    结合上下文识别到人，报告里按这个口径描述，不夸大成「完全匿名」。
    """
    s = str(text or "")
    if name:
        s = s.replace(name, mask_name(name))
    return mask_text(s)


def mask_name(name):
    if not name:
        return ""
    if len(name) <= 1:
        return name
    return name[0] + "*" * (len(name) - 1)


def workdays_between(start_ms, end_ms):
    """工作日口径：周一至周五各计 1 天，周末不计入（与 KB-02 一致）。"""
    if not start_ms or not end_ms or end_ms <= start_ms:
        return 0
    start = datetime.fromtimestamp(start_ms / 1000).date()
    end = datetime.fromtimestamp(end_ms / 1000).date()
    days = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)   # 逐日推进，周六周日不计入
        if cursor.weekday() < 5:
            days += 1
    return days


# --------------------------------------------------------------------------
# 数据库初始化
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
  password_hash TEXT NOT NULL, salt TEXT NOT NULL, title TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS applications (
  id TEXT PRIMARY KEY, candidate_name TEXT, phone TEXT, email TEXT, id_card TEXT, resume_summary TEXT,
  job_id TEXT, current_stage TEXT, owner TEXT, interviewer_id TEXT,
  eval_result TEXT, notes TEXT, reject_reason TEXT,
  created_at INTEGER, updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS stage_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, app_id TEXT, stage TEXT, action TEXT,
  operator_id TEXT, operator_role TEXT, note TEXT, created_at INTEGER
);
CREATE TABLE IF NOT EXISTS op_logs (
  log_id TEXT PRIMARY KEY, operator_id TEXT, operator_role TEXT,
  target_type TEXT, target_id TEXT, action TEXT,
  before_value TEXT, after_value TEXT, result TEXT, reason TEXT,
  request_id TEXT, created_at INTEGER
);
CREATE TABLE IF NOT EXISTS ai_runs (
  ai_run_id TEXT PRIMARY KEY, target_id TEXT, task_name TEXT, prompt_version TEXT,
  model_name TEXT, source TEXT, input_summary TEXT, input_masked TEXT,
  output_result TEXT, run_status TEXT, error_type TEXT, error_message TEXT,
  latency_ms INTEGER, need_human_review INTEGER, created_at INTEGER,
  -- 分别留存，避免「一个字段扛四种含义」：模型原始输出 / 归一化结果 / 本地降级结果 / 输出类型
  raw_output TEXT, normalized_output TEXT, fallback_output TEXT,
  output_type TEXT, fault_mode TEXT, issue_type TEXT
);
CREATE TABLE IF NOT EXISTS ai_reviews (
  review_id TEXT PRIMARY KEY, ai_run_id TEXT, target_id TEXT, decision TEXT,
  comment TEXT, edited_result TEXT, operator_id TEXT, operator_role TEXT, created_at INTEGER,
  edited_diff TEXT   -- AI 结果与人工修改结果的差异摘要（JSON）
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY, value TEXT
);
-- 同一运行、同一人只允许一条复核记录（防并发重复提交的最后一道闸）
CREATE UNIQUE INDEX IF NOT EXISTS uq_review_run_user ON ai_reviews(ai_run_id, operator_id);
-- 查询索引：日志按时间倒序取最近 N 条、按对象回溯、指标按时间聚合
CREATE INDEX IF NOT EXISTS idx_op_logs_created  ON op_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_op_logs_target   ON op_logs(target_id, action, created_at);
CREATE INDEX IF NOT EXISTS idx_ai_runs_created  ON ai_runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_runs_target   ON ai_runs(target_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reviews_target   ON ai_reviews(target_id);
CREATE INDEX IF NOT EXISTS idx_history_app      ON stage_history(app_id, id);
CREATE INDEX IF NOT EXISTS idx_sessions_user    ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(created_at);
CREATE INDEX IF NOT EXISTS idx_apps_interviewer ON applications(interviewer_id);
"""

DEMO_USERS = [
    ("U001", "hr01", "小青", "HR", "hr123456", "招聘专员 · 全量申请"),
    ("U002", "iv01", "王工", "INTERVIEWER", "iv123456", "测试团队负责人 · 仅本人负责申请"),
    ("U003", "admin", "陈工", "ADMIN", "admin123456", "系统管理员 · 仅运行与审计"),
]


def _ensure_columns(conn, table, cols):
    """给已存在的库补列：SQLite 没有 ADD COLUMN IF NOT EXISTS，只能先查 PRAGMA。"""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    for name, typ in cols:
        if name not in have:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, typ))
    return [c for c, _ in cols if c not in have]


def init_db(force=False):
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    fresh = force or not os.path.exists(DB_PATH)
    if force and os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    conn = db()
    conn.executescript(SCHEMA)

    # 会话令牌只存 SHA-256：旧库若还是明文 token 列，先清空（全部失效，需重新登录）再改名
    scols = [r["name"] for r in conn.execute("PRAGMA table_info(sessions)")]
    if "token" in scols and "token_hash" not in scols:
        conn.execute("DELETE FROM sessions")
        conn.execute("ALTER TABLE sessions RENAME COLUMN token TO token_hash")
        print("[migrate] sessions.token -> token_hash，已清空明文令牌")
    added = _ensure_columns(conn, "ai_runs", [
        ("raw_output", "TEXT"), ("normalized_output", "TEXT"), ("fallback_output", "TEXT"),
        ("output_type", "TEXT"), ("fault_mode", "TEXT"), ("issue_type", "TEXT")])
    added += _ensure_columns(conn, "ai_reviews", [("edited_diff", "TEXT")])
    added += _ensure_columns(conn, "applications", [("id_card", "TEXT")])
    if added:
        print("[migrate] 补充字段：%s" % ", ".join(added))

    # 用户
    for uid, uname, name, role, pwd, title in DEMO_USERS:
        salt = "f4demo"
        conn.execute(
            "INSERT OR IGNORE INTO users (id,username,name,role,password_hash,salt,title) VALUES (?,?,?,?,?,?,?)",
            (uid, uname, name, role, hash_password(pwd, salt), salt, title),
        )
    # 业务数据
    if conn.execute("SELECT COUNT(*) c FROM applications").fetchone()["c"] == 0 and os.path.exists(SEED_PATH):
        seed = json.load(open(SEED_PATH, encoding="utf-8"))
        # 演示数据的时间按「相对今天」生成，保证阶段停留与超期提示符合真实节奏
        offsets = {"A001": 4, "A002": 2, "A003": 12, "A004": 3, "A005": 0, "A006": 6}
        for app in seed["applications"]:
            cand = app["candidate"]
            app["updatedAt"] = now_ms() - offsets.get(app["id"], 2) * 86400000
            app["createdAt"] = app["updatedAt"] - 6 * 86400000
            conn.execute(
                "INSERT INTO applications (id,candidate_name,phone,email,id_card,resume_summary,job_id,current_stage,"
                "owner,interviewer_id,eval_result,notes,reject_reason,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    app["id"], cand["name"], cand["phone"], cand["email"], cand.get("idCard"), cand["resumeSummary"],
                    app["jobId"], app["currentStage"], app.get("owner"), app.get("interviewerId"),
                    app.get("evalResult"), app.get("notes"), app.get("rejectReason"),
                    app.get("createdAt"), app.get("updatedAt"),
                ),
            )
            conn.execute(
                "INSERT INTO stage_history (app_id,stage,action,operator_id,operator_role,note,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (app["id"], "简历待处理", "创建申请", "U001", "HR", "种子数据导入", app.get("createdAt")),
            )
            conn.execute(
                "INSERT INTO stage_history (app_id,stage,action,operator_id,operator_role,note,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (app["id"], app["currentStage"], "导入当前阶段", "U001", "HR", "种子数据导入", app.get("updatedAt")),
            )
    conn.execute("INSERT OR IGNORE INTO settings (key,value) VALUES ('fault_mode','none')")
    conn.execute("INSERT OR IGNORE INTO settings (key,value) VALUES ('db_initialized_at',?)", (str(now_ms()),))
    conn.commit()
    conn.close()
    print("[init] 数据库就绪：%s（fresh=%s）" % (DB_PATH, fresh))


def get_setting(key, default=""):
    conn = db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key, value):
    conn = db()
    conn.execute("INSERT INTO settings (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------
# 会话 / 权限
# --------------------------------------------------------------------------
ROLE_PERMS = {
    "HR": {"view_all", "create_app", "advance", "reject", "run_ai", "review"},
    "INTERVIEWER": {"view_assigned", "view_ai", "evaluate"},
    "ADMIN": {"admin_ops", "view_logs", "view_metrics"},
}


def sval(body, key, default=""):
    """从请求体取字符串字段：类型不是字符串时一律按缺省值处理。

    直接 len()/strip() 一个数字或对象会抛 TypeError/AttributeError，
    而这层异常此前没人接，最终表现为「连接被直接断开、客户端看不到任何状态码」。
    约束按入口统一做，而不是在每个字段上各写一遍 if。
    """
    v = (body or {}).get(key)
    return v if isinstance(v, str) else default


def new_id(prefix):
    return "%s%s%04d" % (prefix, datetime.now().strftime("%Y%m%d%H%M%S"), random.randint(0, 9999))


# --------------------------------------------------------------------------
# 轻量限流 / 去重（进程内，重启清零）
# --------------------------------------------------------------------------
def _prune(bucket, window_ms, now):
    """桶过大时清掉过期键，避免内存随攻击次数线性增长。"""
    if len(bucket) <= _THROTTLE_MAX_KEYS:
        return
    for k in [k for k, v in bucket.items() if now - v[0] >= window_ms]:
        bucket.pop(k, None)


def login_blocked(key):
    """返回 (是否拦截, 需等待秒数)。"""
    now = now_ms()
    with _THROTTLE_LOCK:
        st = _LOGIN_FAILS.get(key)
        if not st or now - st[0] >= LOGIN_WINDOW_MS:
            return False, 0
        if st[1] >= LOGIN_MAX_FAILS:
            return True, max(1, int((LOGIN_WINDOW_MS - (now - st[0])) / 1000))
    return False, 0


def note_login_fail(key):
    """记一次失败；返回本次是否要写审计日志（首条 + 触发限流那一条）。"""
    now = now_ms()
    with _THROTTLE_LOCK:
        st = _LOGIN_FAILS.get(key)
        if not st or now - st[0] >= LOGIN_WINDOW_MS:
            _LOGIN_FAILS[key] = [now, 1]
            return True
        st[1] += 1
        _prune(_LOGIN_FAILS, LOGIN_WINDOW_MS, now)
        return st[1] == LOGIN_MAX_FAILS


def clear_login_fail(key):
    with _THROTTLE_LOCK:
        _LOGIN_FAILS.pop(key, None)


def once_in_window(key, window_ms):
    """同一键在窗口内只返回一次 True：用于给会重复触发的审计日志降噪。"""
    now = now_ms()
    with _THROTTLE_LOCK:
        st = _DENIED_MARKS.get(key)
        if st and now - st[0] < window_ms:
            return False
        _DENIED_MARKS[key] = [now, 1]
        _prune(_DENIED_MARKS, window_ms, now)
        return True


def db_health():
    """带 30 秒缓存的健康检查，返回 (integrity, missing_tables)。

    与单纯的 integrity_check 的区别：先确认必需业务表存在，再查完整性。
    否则「库文件被删/路径指错」时会新建空库并通过完整性检查，健康接口却报 ok。
    """
    now = now_ms()
    if now - _HEALTH_CACHE["ts"] < _HEALTH_TTL_MS:
        return _HEALTH_CACHE["ok"], _HEALTH_CACHE["missing"]
    missing = []
    try:
        conn = db()
        try:
            have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = [t for t in HEALTH_REQUIRED_TABLES if t not in have]
            ok = "missing_tables" if missing else conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:
        ok, missing = "unavailable:%s" % str(exc)[:80], []
    _HEALTH_CACHE.update({"ts": now, "ok": ok, "missing": missing})
    return ok, missing


def db_integrity():
    """兼容旧调用：只取完整性结论。"""
    return db_health()[0]


def login(username, password):
    conn = db()
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    conn.close()
    if not row or hash_password(password, row["salt"]) != row["password_hash"]:
        return None, "账号或密码错误"
    token = base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
    # 库里只存 token 的 SHA-256：即使库文件被拷走，也拿不到可直接重放的明文会话
    token_hash = sha256(token)
    conn = db()
    # 顺手清理过期会话：避免 sessions 只增不减（登录一次留一行，长期运行会无限膨胀）
    conn.execute("DELETE FROM sessions WHERE created_at < ?", (now_ms() - SESSION_TTL_MS,))
    conn.execute("INSERT INTO sessions (token_hash,user_id,created_at) VALUES (?,?,?)", (token_hash, row["id"], now_ms()))
    conn.commit()
    conn.close()
    return {"token": token, "user": {"id": row["id"], "name": row["name"], "role": row["role"], "title": row["title"]}}, None


def user_by_token(token):
    if not token:
        return None
    conn = db()
    # 过期判定必须在服务端做：Cookie 的 Max-Age 只是浏览器行为，拿旧 token 直接请求仍然有效
    row = conn.execute(
        "SELECT u.*, s.created_at AS login_at FROM sessions s JOIN users u ON u.id=s.user_id "
        "WHERE s.token_hash=? AND s.created_at >= ?",
        (sha256(token), now_ms() - SESSION_TTL_MS),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {"id": row["id"], "name": row["name"], "role": row["role"], "title": row["title"], "loginAt": row["login_at"]}


def has_perm(user, perm):
    return perm in ROLE_PERMS.get(user["role"], set())


def can_view(user, app):
    if user["role"] == "HR":
        return True
    if user["role"] == "INTERVIEWER":
        return app["interviewer_id"] == user["id"]
    return False  # 管理员不查看候选人材料


def view_app(user, app):
    """按角色输出视图：联系方式、简历摘要均按最小可见原则处理。"""
    can_see_full = user["role"] == "HR"
    data = {
        "id": app["id"],
        "candidateName": app["candidate_name"] if can_see_full else mask_name(app["candidate_name"]),
        "phone": app["phone"] if can_see_full else mask_phone(app["phone"]),
        "email": app["email"] if can_see_full else mask_email(app["email"]),
        "idCard": (app["id_card"] or "") if can_see_full else mask_id_str(app["id_card"] or ""),
        "resumeSummary": app["resume_summary"] if can_see_full else mask_resume(app["resume_summary"], app["candidate_name"]),
        "jobId": app["job_id"],
        "currentStage": app["current_stage"],
        "owner": app["owner"],
        "interviewerId": app["interviewer_id"],
        "evalResult": app["eval_result"],
        "notes": app["notes"] if can_see_full else "",
        # 淘汰原因是 HR 手写的自由文本，历史数据可能残留未脱敏内容；
        # 这里对非 HR 再脱一次，保证「读」这条路径也不泄露
        "rejectReason": app["reject_reason"] if can_see_full else mask_text(app["reject_reason"]),
        "createdAt": app["created_at"],
        "updatedAt": app["updated_at"],
        "stayWorkdays": workdays_between(app["updated_at"], now_ms()),
        "slaWorkdays": SLA_WORKDAYS.get(app["current_stage"]),
    }
    return data


def ai_run_view(user, row):
    """AI 运行记录同样要按角色裁剪。

    只对手机号/邮箱做正则脱敏是不够的：input_masked 里原样保存了简历正文，
    面试官读详情接口时，application.resumeSummary 是占位符，aiRuns[].input_masked
    却把整份简历带了出去——材料访问控制就这么被旁路了。
    """
    data = dict(row)
    role = user["role"]
    if role == "HR":
        return data
    # 非 HR：只给「运行元数据 + 必要建议」，模型原文/归一化/降级原文一律不下发。
    # 只删 input_masked 是不够的——raw_output 里就是模型看到的简历原文。
    keep = {"ai_run_id", "target_id", "task_name", "prompt_version", "model_name", "source",
            "input_summary", "run_status", "error_type", "error_message", "latency_ms",
            "need_human_review", "created_at", "output_type", "fault_mode", "issue_type"}
    if role == "INTERVIEWER":
        keep.add("output_result")      # 面试官需要看建议本身，但仍拿不到模型原文
    return {k: v for k, v in data.items() if k in keep}


def permissions_for(user, app):
    return {
        "canAdvance": has_perm(user, "advance") and app["current_stage"] not in TERMINAL,
        "canReject": has_perm(user, "reject") and app["current_stage"] not in TERMINAL,
        "canRunAi": has_perm(user, "run_ai") and app["current_stage"] not in TERMINAL,
        "canReview": has_perm(user, "review"),
        "canEvaluate": has_perm(user, "evaluate") and can_view(user, app) and app["current_stage"] not in TERMINAL,
        "canViewMaterial": user["role"] == "HR",
    }


# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------
def _insert_log(conn, user, target_type, target_id, action, before, after, result, reason=""):
    """在给定连接上写一条审计日志（不提交）。供同事务调用，避免「业务已改、日志未写」的断链。"""
    lid = new_id("LOG")
    rid = "REQ" + lid[-8:]
    conn.execute(
        "INSERT INTO op_logs (log_id,operator_id,operator_role,target_type,target_id,action,"
        "before_value,after_value,result,reason,request_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            lid, user["id"] if user else "anonymous", user["role"] if user else "NONE",
            target_type, target_id, action,
            mask_text(json.dumps(before, ensure_ascii=False)) if before is not None else "",
            mask_text(json.dumps(after, ensure_ascii=False)) if after is not None else "",
            result, mask_text(reason or ""), rid, now_ms(),
        ),
    )
    return lid


def log_op(user, target_type, target_id, action, before, after, result, reason="", conn=None):
    """写审计日志。conn 不为空时复用调用方事务（业务变更与日志同生共死）。"""
    if conn is not None:
        return _insert_log(conn, user, target_type, target_id, action, before, after, result, reason)
    c = db()
    lid = _insert_log(c, user, target_type, target_id, action, before, after, result, reason)
    c.commit()
    c.close()
    return lid


def evaluate_app(user, app, comment):
    """面试官提交技术评估：写入 eval_result，并留一条 EVALUATE 日志。

    只允许本人负责的申请、非终态；意见落库前脱敏（评估里可能带手机号/邮箱）。
    不修改 updated_at：阶段停留时间按「进入本阶段」算，不能因为写评估把超期提醒清零。
    """
    text = (comment or "").strip()
    if len(text) < 5:
        return 400, "评估意见至少 5 个字"
    if len(text) > MAX_EVAL_LEN:
        return 400, "评估意见过长：最多 %d 字，当前 %d 字" % (MAX_EVAL_LEN, len(text))
    if app["current_stage"] in TERMINAL:
        return 409, "申请已处于终态（%s），不再接受面试评估" % app["current_stage"]

    safe = mask_text(text)
    conn = db()
    conn.execute("UPDATE applications SET eval_result=? WHERE id=?", (safe, app["id"]))
    try:
        log_op(user, "Application", app["id"], "EVALUATE",
               {"evalResult": app["eval_result"] or ""}, {"evalResult": safe},
               "SUCCESS", "提交面试评估", conn=conn)
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise
    conn.close()
    return 200, "面试评估已保存"


def should_log_view(user, app_id):
    """同一人短时间内重复打开同一申请，只记第一条浏览日志。

    既保留「AI 建议被谁看过」的追溯能力，又避免反复点开把 op_logs 刷成浏览流水。
    """
    conn = db()
    row = conn.execute(
        "SELECT created_at FROM op_logs WHERE operator_id=? AND target_id=? "
        "AND action='VIEW' AND result='SUCCESS' ORDER BY created_at DESC LIMIT 1",
        (user["id"], app_id),
    ).fetchone()
    conn.close()
    return not row or (now_ms() - row["created_at"]) >= VIEW_DEDUP_MS


# --------------------------------------------------------------------------
# 规则引擎（AI 不可用时的兜底，也是 mock 模式）
# --------------------------------------------------------------------------
JOB = {
    "jobId": "J001",
    "title": "测试工程师",
    "department": "质量保障部",
    "level": "中级（3-5 年）",
    "jdSummary": "负责产品功能测试与接口测试；具备自动化测试经验；熟悉 Python/pytest 优先；有 AI 测试经验者加分。",
    "mustHave": [
        {"name": "功能测试用例设计", "keywords": ["功能测试", "用例设计", "测试用例", "黑盒"]},
        {"name": "接口测试", "keywords": ["接口测试", "接口自动化", "postman"]},
        {"name": "脚本语言", "keywords": ["python", "脚本", "pytest", "java", "shell"]},
        {"name": "自动化测试", "keywords": ["自动化测试", "自动化", "selenium", "ui 自动化"]},
    ],
    "bonusSkills": ["性能测试", "AI 测试", "CI/CD", "安全测试"],
}


def match_must(resume):
    text = (resume or "").lower()
    hits, missing = [], []
    for cat in JOB["mustHave"]:
        (hits if any(k.lower() in text for k in cat["keywords"]) else missing).append(cat["name"])
    return hits, missing


def rule_engine(app, now=None):
    """本地规则建议：与 F3 的 N5 提示词规则同源，可作为 AI 降级兜底。"""
    now = now or now_ms()
    stage = app["current_stage"]
    stay = workdays_between(app["updated_at"], now)
    limit = SLA_WORKDAYS.get(stage, 0)
    hits, missing = match_must(app["resume_summary"])
    idx = STAGES.index(stage) if stage in STAGES else -1
    next_stage = STAGES[idx + 1] if 0 <= idx < len(STAGES) - 1 else None
    out = {
        "recommendation": "人工复核",
        "targetStage": None,
        "reason": "",
        "evidence": [],
        "risks": [],
        "missingInformation": [],
        "nextStep": "",
        "needHumanReview": True,
        "confidence": 0.6,
    }
    if stage in TERMINAL:
        out.update(recommendation="无需操作", reason="申请已处于终态，系统不再建议推进。", nextStep="无需操作", confidence=0.98)
        return out
    out["evidence"].append("当前阶段「%s」已停留 %d 个工作日（时限 %d 个工作日）" % (stage, stay, limit))
    out["evidence"].append("简历命中 %d/%d 类必须能力" % (len(hits), len(JOB["mustHave"])))
    if not (app["resume_summary"] or "").strip() or not (app["eval_result"] or "").strip():
        out.update(
            recommendation="需补充信息",
            reason="简历摘要或已有评估结果为空，无法据此判断是否推进。",
            missingInformation=[x for x, cond in [("简历摘要", not (app["resume_summary"] or "").strip()), ("评估结果", not (app["eval_result"] or "").strip())] if cond],
            nextStep="由 HR 补齐材料后再触发 AI 分析",
            confidence=0.9,
        )
        return out
    if stage == "人工评估":
        out.update(
            recommendation="人工复核",
            targetStage=None,
            reason="已进入最终评估阶段，是否录用必须由用人部门与 HR 共同确认，AI 不给出自动结论。",
            nextStep="由用人部门负责人组织终面评议并给出结论",
            risks=["AI 不得自动作出录用决定"],
            confidence=0.9,
        )
        return out
    if len(missing) >= 2:
        out.update(
            recommendation="淘汰（需人工确认）",
            targetStage=None,
            reason="简历仅命中 %d/%d 类必须能力，缺失 %s，不满足岗位基本要求。" % (len(hits), len(JOB["mustHave"]), "、".join(missing)),
            nextStep="由 HR 核实缺失能力后决定是否淘汰",
            confidence=0.72,
        )
    elif len(missing) == 1:
        out.update(
            recommendation="人工复核",
            reason="简历命中 %d/%d 类必须能力，缺少「%s」，需人工确认是否可通过初筛。" % (len(hits), len(JOB["mustHave"]), missing[0]),
            nextStep="由测试负责人针对缺失能力做一次电话初筛",
            confidence=0.66,
        )
    else:
        out.update(
            recommendation="推进到「%s」" % next_stage,
            targetStage=next_stage,
            reason="简历命中全部 %d 类必须能力，当前阶段评估未发现阻塞项。" % len(JOB["mustHave"]),
            nextStep="由 HR 推进阶段并通知下一位负责人",
            needHumanReview=True,
            confidence=0.82,
        )
    if stay > limit:
        out["risks"].append("阶段停留 %d 个工作日已超过时限 %d 个工作日，候选人流失风险上升" % (stay, limit))
    if missing:
        out["risks"].append("简历未见以下必须能力类别的证据：%s" % "、".join(missing))
    if app["current_stage"] == "面试安排" and "周一" in (app["notes"] or ""):
        out["risks"].append("沟通备注提到候选人周一可约，请确认面试时间是否已同步")
    return out


# --------------------------------------------------------------------------
# AI 调用
# --------------------------------------------------------------------------
SYSTEM_PROMPT = """你是企业招聘辅助分析助手。只依据给定数据给出「下一步推进建议」，不得编造经历，不得代替 HR 做录用或淘汰决定。
只输出一个 JSON 对象，字段固定：recommendation、targetStage、reason、evidence、risks、missingInformation、nextStep、needHumanReview、confidence。
规则：终态输出「无需操作」；信息缺失输出「需补充信息」；必须能力缺失≥2 类只能「人工复核」或「淘汰（需人工确认）」；只允许推进到下一个阶段；进入人工评估后不得建议自动录用。"""


def build_ai_input(app, now=None):
    now = now or now_ms()
    stay = workdays_between(app["updated_at"], now)
    payload = {
        "applicationId": app["id"],
        "candidate": "候选人A",  # 姓名不进入模型
        "resumeSummary": mask_text(app["resume_summary"]),  # 手机号/邮箱已脱敏
        "job": {"title": JOB["title"], "level": JOB["level"], "jd": JOB["jdSummary"],
                "mustHave": [c["name"] for c in JOB["mustHave"]], "bonus": JOB["bonusSkills"]},
        "currentStage": app["current_stage"],
        "stayWorkdays": stay,
        "slaWorkdays": SLA_WORKDAYS.get(app["current_stage"]),
        "evalResult": mask_text(app["eval_result"]),
        "notes": mask_text(app["notes"]),
    }
    summary = "%s · %s · 停留%d工作日 · 简历%d字" % (
        app["id"], app["current_stage"], stay, len(app["resume_summary"] or ""))
    return payload, summary


def extract_json_object(text):
    """从模型输出里取出最后一个完整的顶层 JSON 对象。

    扫描时跳过字符串字面量内的花括号：模型常写出 `"reason": "详见 {附件}"` 这类文本，
    直接数字符会把配对算歪、切出非法片段，最终误判成「AI 输出不可解析」而白白降级。
    """
    start, depth, buf = None, 0, None
    in_str, escaped = False, False
    for i, ch in enumerate(text):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                buf = text[start:i + 1]
    return buf


class AIOutputInvalid(Exception):
    """模型输出不是可解析的结构化结果（坏 JSON / 缺字段）。"""


class AIContractInvalid(Exception):
    """能解析，但不满足业务契约（跳阶、布尔类型错、置信度越界等）。"""


def validate_ai_result(app, data):
    """业务契约校验：非法输出不得进入 SUCCESS。"""
    idx = STAGES.index(app["current_stage"]) if app["current_stage"] in STAGES else -1
    next_stage = STAGES[idx + 1] if 0 <= idx < len(STAGES) - 1 else None
    tgt = data.get("targetStage")
    if tgt:
        if tgt not in STAGES:
            raise AIContractInvalid("targetStage 不在阶段列表内：%s" % tgt)
        if tgt != next_stage:
            raise AIContractInvalid("只能推进到下一阶段「%s」，模型给出「%s」" % (next_stage or "无", tgt))
    if not isinstance(data.get("needHumanReview"), bool):
        raise AIContractInvalid("needHumanReview 必须是布尔值")
    conf = data.get("confidence")
    if not isinstance(conf, (int, float)) or not math.isfinite(conf) or not (0 <= conf <= 1):
        raise AIContractInvalid("confidence 必须是 0–1 之间的有限数值")
    for k in ("recommendation", "reason", "nextStep"):
        if len(str(data.get(k) or "")) > 500:
            raise AIContractInvalid("%s 超长（>500 字）" % k)
    for k in ("evidence", "risks", "missingInformation"):
        if len(data.get(k) or []) > 20:
            raise AIContractInvalid("%s 条目过多（>20）" % k)


def parse_ai_output(raw):
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    # 快路径：绝大多数返回就是纯 JSON，直接解析比逐字扫描更快也更准
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if not isinstance(data, dict):
        buf = extract_json_object(text)
        if not buf:
            raise AIOutputInvalid("未找到 JSON 对象")
        try:
            data = json.loads(buf)
        except Exception as exc:
            raise AIOutputInvalid("JSON 解析失败：%s" % exc)
    required = ["recommendation", "reason", "needHumanReview"]
    missing = [k for k in required if k not in data]
    if missing:
        raise AIOutputInvalid("输出字段缺失：%s" % "、".join(missing))
    data.setdefault("targetStage", None)
    data.setdefault("evidence", [])
    data.setdefault("risks", [])
    data.setdefault("missingInformation", [])
    data.setdefault("nextStep", "")
    data.setdefault("confidence", 0.0)
    # 真实模型常把「数组字段」写成一段话或分号串（如 evidence 直接给字符串）。
    # 契约要求数组，这里统一归一化，避免前端 .map 直接抛错导致详情页白屏。
    for k in ("evidence", "risks", "missingInformation"):
        v = data.get(k)
        if v is None:
            data[k] = []
        elif isinstance(v, str):
            # 只按分号/换行切分；顿号常用于同一句内的并列词，切开反而破坏语义
            parts = [p.strip(" 　·-—*") for p in re.split(r"[;；\n]+", v)]
            data[k] = [p for p in parts if p]
        elif isinstance(v, (list, tuple)):
            data[k] = [str(x).strip() for x in v if str(x).strip()]
        else:
            data[k] = [str(v)]
    # recommendation / reason / nextStep 必须是字符串（有的模型把 nextStep 返回成数组）
    for k in ("recommendation", "reason", "nextStep"):
        v = data.get(k)
        if isinstance(v, (list, tuple)):
            data[k] = "；".join(str(x) for x in v)
        elif v is not None and not isinstance(v, str):
            data[k] = str(v)
    try:
        data["confidence"] = round(float(data.get("confidence") or 0.0), 2)
    except (TypeError, ValueError):
        data["confidence"] = 0.0
    return data


def call_model(payload, cfg):
    url = cfg["ai"]["baseUrl"].rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": cfg["ai"]["model"],
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps({"task": "候选人推进建议", "input": payload}, ensure_ascii=False)},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + cfg["ai"]["apiKey"],
    })
    with urllib.request.urlopen(req, timeout=cfg["ai"]["timeout"]) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def prompt_version_of(cfg):
    """Prompt 版本以配置为准，避免代码里写死一个值、配置里填另一个值。"""
    return ((cfg or {}).get("ai") or {}).get("promptVersion") or PROMPT_VERSION


def classify_issue(status, error_type, fault, result):
    """F5 评测用的 issueType：一行一次运行，标注这次运行的主要问题类型。"""
    if status == "FAILED":
        return error_type or "AI_CALL_FAILED"
    if status == "FALLBACK":
        return error_type or ("FAULT_%s" % (fault or "unknown").upper())
    try:
        conf = float((result or {}).get("confidence") or 0)
    except (TypeError, ValueError):
        conf = 0.0
    if conf is not None and 0 <= conf < 0.6:
        return "LOW_CONFIDENCE"
    return "NONE"


def run_ai(app, cfg):
    """返回 (run记录, 用户提示)。失败/降级都保留记录，绝不覆盖历史成功结果。

    四种产物分开存，避免一个 output_result 同时承担「原始输出 / 归一化结果 / 降级结果」三种含义：
      raw_output        模型或规则引擎的原始返回文本
      normalized_output 解析归一化后的结构化结果（仅成功时有）
      fallback_output   降级时本地规则生成的结果（仅降级时有）
      output_result     页面展示用的最终结果（成功=normalized，降级=fallback）
    """
    if app["current_stage"] not in STAGES and app["current_stage"] not in TERMINAL:
        raise AIContractInvalid("当前阶段不在合法阶段列表内：%s" % app["current_stage"])
    payload, summary = build_ai_input(app)
    fault = get_setting("fault_mode", "none")
    pver = prompt_version_of(cfg)
    started = time.perf_counter()
    has_key = bool(cfg["ai"]["apiKey"])

    source = "real" if has_key else "mock"
    model_name = (cfg["ai"]["model"] or "real-model") if has_key else "mock-rule-engine"
    output_type = "real_model" if has_key else "mock_rules"
    status, error_type, error_msg = "SUCCESS", "", ""
    raw_text = normalized_text = fallback_text = ""
    result = None

    try:
        if fault != "none":
            # 故障注入：即使配了真实 Key，本次也不产生真实模型输出，必须标成 fault_injected
            source, model_name, output_type = "fault_injected", "fault-injected", "fallback_rules"
            if fault == "fail":
                raise ConnectionError("模型服务返回 502（故障注入）")
            if fault == "timeout":
                time.sleep(1.2)
                raise TimeoutError("模型响应超时（故障注入）")
            if fault == "badjson":
                raw_text = "抱歉，我无法按指定格式输出，建议结合简历进一步评估。"
            elif fault == "missing":
                raw_text = json.dumps({"reason": "缺少关键字段的模拟输出", "needHumanReview": True}, ensure_ascii=False)
            else:
                raise ValueError("未知故障模式：%s" % fault)
        elif has_key:
            raw_text = call_model(payload, cfg)
        else:
            raw_text = json.dumps(rule_engine(app), ensure_ascii=False)

        try:
            result = parse_ai_output(raw_text)
            validate_ai_result(app, result)
        except AIContractInvalid:
            raise
        except AIOutputInvalid:
            raise
        except Exception as exc:
            raise AIOutputInvalid(str(exc))
        normalized_text = json.dumps(result, ensure_ascii=False)
    except AIContractInvalid as exc:
        error_type, error_msg = "AI_OUTPUT_CONTRACT_INVALID", str(exc)[:200]
        if cfg["ai"].get("fallbackToRules", True):
            result = rule_engine(app)
            result["reason"] = "【降级建议·输出不合契约】" + result["reason"]
            status, output_type = "FALLBACK", "fallback_rules"
            fallback_text = json.dumps(result, ensure_ascii=False)
        else:
            result, status, output_type = None, "FAILED", "failed"
    except AIOutputInvalid as exc:
        error_type, error_msg = "AI_OUTPUT_INVALID", str(exc)[:200]
        if cfg["ai"].get("fallbackToRules", True):
            result = rule_engine(app)
            result["reason"] = "【降级建议·输出不可解析】" + result["reason"]
            status, output_type = "FALLBACK", "fallback_rules"
            fallback_text = json.dumps(result, ensure_ascii=False)
        else:
            result, status, output_type = None, "FAILED", "failed"
    except Exception as exc:
        error_type = "AI_TIMEOUT" if isinstance(exc, TimeoutError) else "AI_CALL_FAILED"
        error_msg = str(exc)[:200]
        if cfg["ai"].get("fallbackToRules", True):
            result = rule_engine(app)
            result["reason"] = "【降级建议·AI不可用】" + result["reason"]
            status = "FALLBACK"
            output_type = "fallback_rules"
            fallback_text = json.dumps(result, ensure_ascii=False)
        else:
            result = None
            status = "FAILED"
            output_type = "failed"

    latency = max(0.1, round((time.perf_counter() - started) * 1000, 1))
    issue = classify_issue(status, error_type, fault, result)
    rid = new_id("AIR")
    conn = db()
    conn.execute(
        "INSERT INTO ai_runs (ai_run_id,target_id,task_name,prompt_version,model_name,source,input_summary,"
        "input_masked,output_result,run_status,error_type,error_message,latency_ms,need_human_review,created_at,"
        "raw_output,normalized_output,fallback_output,output_type,fault_mode,issue_type) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rid, app["id"], "候选人推进建议", pver, model_name, source, summary,
            mask_text(json.dumps(payload, ensure_ascii=False)),
            json.dumps(result, ensure_ascii=False) if result else "",
            status, error_type, error_msg, latency,
            1 if (result or {}).get("needHumanReview", True) else 0, now_ms(),
            raw_text, normalized_text, fallback_text, output_type, fault, issue,
        ),
    )
    conn.commit()
    conn.close()
    message = {
        "SUCCESS": "AI 建议已生成，请人工复核后决定是否采纳。",
        "FALLBACK": "AI 分析暂时不可用（%s），已自动切换本地规则建议，仅供人工参考；业务可继续人工处理。" % error_type,
        "FAILED": "AI 分析失败（%s），本次未生成建议，请人工处理。" % error_type,
    }[status]
    rec = {
        "aiRunId": rid, "status": status, "source": source, "outputType": output_type,
        "issueType": issue, "promptVersion": pver, "faultMode": fault,
        "errorType": error_type, "latencyMs": latency, "result": result,
        "inputSummary": summary, "message": message,
    }
    return rec, message


def get_app(app_id):
    conn = db()
    row = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    conn.close()
    return row


def next_app_id(conn):
    """按 A001、A002… 递增，避免用时间戳当编号（列表排序会乱）。"""
    max_no = 0
    for row in conn.execute("SELECT id FROM applications WHERE id LIKE 'A%'").fetchall():
        m = re.fullmatch(r"A(\d+)", row["id"] or "")
        if m:
            max_no = max(max_no, int(m.group(1)))
    return "A%03d" % (max_no + 1)


def create_app(user, body):
    """新增候选人：HR 录入后进入看板，初始阶段固定「简历待处理」，并写审计日志。

    校验顺序与提示语按「能直接告诉 HR 哪里填错」来写，不做静默截断。
    """
    name = sval(body, "candidateName").strip()
    phone = sval(body, "phone").strip()
    email = sval(body, "email").strip()
    id_card = sval(body, "idCard").strip().upper()
    resume = sval(body, "resumeSummary").strip()
    notes = sval(body, "notes").strip()

    if not name:
        return 400, "请填写候选人姓名", None
    if len(name) > MAX_NAME_LEN:
        return 400, "姓名过长：最多 %d 字" % MAX_NAME_LEN, None
    if not PHONE_FULL_RE.match(phone):
        return 400, "手机号格式不正确：需 11 位且以 13–19 开头（如 13800138000），当前为 %s" % phone, None
    if email and not EMAIL_FULL_RE.match(email):
        return 400, "邮箱格式不正确", None
    if id_card and not valid_id_card(id_card):
        return 400, "身份证号格式不正确：需 18 位、最后一位可为 X，且校验位要通过", None
    if len(resume) < 10:
        return 400, "简历摘要至少 10 个字，否则 AI 无法给出有效建议", None
    if len(resume) > MAX_RESUME_LEN:
        return 400, "简历摘要过长：最多 %d 字，当前 %d 字" % (MAX_RESUME_LEN, len(resume)), None
    if len(notes) > MAX_NOTE_LEN:
        return 400, "备注过长：最多 %d 字" % MAX_NOTE_LEN, None

    conn = db()
    dup = conn.execute(
        "SELECT id FROM applications WHERE phone=? AND job_id=? AND current_stage<>'已淘汰'",
        (phone, JOB["jobId"]),
    ).fetchone()
    if dup:
        conn.close()
        return 409, "该手机号已有进行中的申请（%s），请勿重复提交" % dup["id"], None
    if id_card:
        dup2 = conn.execute(
            "SELECT id FROM applications WHERE id_card=? AND job_id=? AND current_stage<>'已淘汰'",
            (id_card, JOB["jobId"]),
        ).fetchone()
        if dup2:
            conn.close()
            return 409, "该身份证号已有进行中的申请（%s），请勿重复提交" % dup2["id"], None

    app_id = next_app_id(conn)
    now = now_ms()
    owner = "HR-" + user["name"]
    conn.execute(
        "INSERT INTO applications (id,candidate_name,phone,email,id_card,resume_summary,job_id,current_stage,"
        "owner,interviewer_id,eval_result,notes,reject_reason,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (app_id, name, phone, email, id_card or None, resume, JOB["jobId"], "简历待处理",
         owner, None, "", notes, None, now, now),
    )
    conn.execute(
        "INSERT INTO stage_history (app_id,stage,action,operator_id,operator_role,note,created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (app_id, "简历待处理", "创建申请", user["id"], user["role"], "HR 手工新增", now),
    )
    try:
        # 与业务写入同一事务：新增成功但没日志的情况不允许出现
        log_op(user, "Application", app_id, "CREATE", None,
               {"stage": "简历待处理", "candidate": mask_name(name), "phone": mask_phone(phone),
                "idCard": mask_id_str(id_card)},
               "SUCCESS", "新增候选人", conn=conn)
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise
    conn.close()
    return 200, "已新增候选人 %s（%s），初始阶段「简历待处理」" % (name, app_id), app_id


def advance_stage(user, app, to_stage, note=""):
    if len(note or "") > MAX_NOTE_LEN:
        return 400, "推进备注过长：最多 %d 字，当前 %d 字" % (MAX_NOTE_LEN, len(note))
    if app["current_stage"] in TERMINAL:
        return 409, "申请已处于终态（%s），不能再推进" % app["current_stage"]
    if app["current_stage"] not in STAGES:
        return 400, "当前阶段非法：%s" % app["current_stage"]
    idx = STAGES.index(app["current_stage"])
    expected = STAGES[idx + 1] if idx + 1 < len(STAGES) else None
    if to_stage == app["current_stage"]:
        return 409, "目标阶段与当前阶段相同，请勿重复提交"
    if to_stage != expected:
        return 400, "不允许跳阶：当前「%s」只能推进到「%s」" % (app["current_stage"], expected)
    conn = db()
    # 并发保护：把「当前阶段」写进 WHERE，让数据库做原子判定。
    # 两个请求同时到达时，只有第一个能命中旧阶段，第二个 rowcount=0 → 拒绝，
    # 从而保证「一次变更只产生一条日志」，不会出现双成功。
    cur = conn.execute(
        "UPDATE applications SET current_stage=?, updated_at=? WHERE id=? AND current_stage=?",
        (to_stage, now_ms(), app["id"], app["current_stage"]),
    )
    if cur.rowcount == 0:
        conn.close()
        return 409, "该申请已被其他操作推进或变更，请刷新后重试"
    conn.execute(
        "INSERT INTO stage_history (app_id,stage,action,operator_id,operator_role,note,created_at) VALUES (?,?,?,?,?,?,?)",
        (app["id"], to_stage, "推进阶段", user["id"], user["role"], mask_text(note), now_ms()),
    )
    # 业务变更与审计日志同一事务提交：要么都成功，要么都不落，避免「改了库但没日志」
    try:
        log_op(user, "Application", app["id"], "CHANGE_STAGE",
               {"stage": app["current_stage"]}, {"stage": to_stage}, "SUCCESS", note, conn=conn)
        conn.commit()
    finally:
        conn.close()
    return 200, "已推进到「%s」" % to_stage


def reject_app(user, app, reason_code, reason):
    reason_code = (reason_code or "其他").strip()
    if len(reason_code) > MAX_CODE_LEN:
        return 400, "淘汰原因类型过长：最多 %d 字，当前 %d 字" % (MAX_CODE_LEN, len(reason_code))
    if reason_code not in REJECT_CODES:
        return 400, "淘汰原因类型不合法：只接受 %s" % "、".join(sorted(REJECT_CODES))
    if app["current_stage"] in TERMINAL:
        return 409, "申请已处于终态（%s），不能重复淘汰" % app["current_stage"]
    if not reason or len(reason.strip()) < 4:
        return 400, "淘汰原因至少填写 4 个字"
    if len(reason or "") > MAX_REASON_LEN:
        return 400, "淘汰原因过长：最多 %d 字，当前 %d 字" % (MAX_REASON_LEN, len(reason))
    conn = db()
    cur = conn.execute(
        "UPDATE applications SET current_stage='已淘汰', reject_reason=?, updated_at=? WHERE id=? AND current_stage=?",
        # 业务表同样要脱敏：这段文本会显示在看板与详情页，且面试官可见。
        # 只在日志里脱敏、不处理业务字段，等于给隐私措施留了一个旁路。
        ("%s：%s" % (reason_code, mask_text(reason.strip())), now_ms(), app["id"], app["current_stage"]),
    )
    if cur.rowcount == 0:
        conn.close()
        return 409, "该申请已被其他操作变更，请刷新后重试"
    conn.execute(
        "INSERT INTO stage_history (app_id,stage,action,operator_id,operator_role,note,created_at) VALUES (?,?,?,?,?,?,?)",
        (app["id"], "已淘汰", "淘汰", user["id"], user["role"], mask_text("%s：%s" % (reason_code, reason)), now_ms()),
    )
    try:
        log_op(user, "Application", app["id"], "REJECT",
               {"stage": app["current_stage"]}, {"stage": "已淘汰", "reason": reason_code}, "SUCCESS", reason, conn=conn)
        conn.commit()
    finally:
        conn.close()
    return 200, "已淘汰并记录原因"


def diff_text(ai_text, human_text):
    """AI 结果与人工修改结果的差异摘要：只记「改了多少、改了哪几段」，不存第二份全文。"""
    a = (ai_text or "").strip()
    b = (human_text or "").strip()
    if not b or a == b:
        return {"changed": False, "ratio": 1.0, "added": 0, "removed": 0, "snippet": ""}
    sm = difflib.SequenceMatcher(None, a, b)
    added = removed = 0
    snippets = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if i2 > i1:
            removed += i2 - i1
        if j2 > j1:
            added += j2 - j1
            if len(snippets) < 3:
                snippets.append(b[j1:j2])
    return {"changed": True, "ratio": round(sm.ratio(), 3), "added": added,
            "removed": removed, "snippet": " / ".join(snippets)[:200]}


def review_ai(user, ai_run, decision, comment, edited_result=""):
    if decision not in ("ADOPT", "REJECT"):
        return 400, "decision 只能是 ADOPT 或 REJECT"
    # 没有有效输出就不允许「采纳」：区分「无 AI 建议可采纳」与「人工业务已处理」两种状态
    if not (ai_run["output_result"] or "").strip():
        return 409, "本次运行没有可采纳的 AI 建议（无有效输出），请按人工流程处理业务，无需在此复核"
    if len(comment or "") > MAX_COMMENT_LEN:
        return 400, "复核意见过长：最多 %d 字，当前 %d 字" % (MAX_COMMENT_LEN, len(comment))
    if len(edited_result or "") > MAX_EDITED_LEN:
        return 400, "人工修改结果过长：最多 %d 字，当前 %d 字" % (MAX_EDITED_LEN, len(edited_result))
    if decision == "REJECT" and not (comment or "").strip():
        return 400, "不采纳必须填写原因"
    conn = db()
    existed = conn.execute("SELECT 1 FROM ai_reviews WHERE ai_run_id=? AND operator_id=?", (ai_run["ai_run_id"], user["id"])).fetchone()
    if existed:
        conn.close()
        return 409, "该运行结果已复核过，请勿重复提交"
    # 人工修改先脱敏，再算差异：否则 edited_result 打码了，edited_diff.snippet 还留着原号码
    safe_edited = mask_text(edited_result or "")
    diff = diff_text(ai_run["output_result"], safe_edited)
    safe_diff = mask_text(json.dumps(diff, ensure_ascii=False))
    try:
        conn.execute(
            "INSERT INTO ai_reviews (review_id,ai_run_id,target_id,decision,comment,edited_result,operator_id,operator_role,created_at,edited_diff) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new_id("REV"), ai_run["ai_run_id"], ai_run["target_id"], decision, mask_text(comment),
             safe_edited, user["id"], user["role"], now_ms(), safe_diff),
        )
    except sqlite3.IntegrityError:
        # 并发下两个请求都通过了存在性检查，由唯一索引兜底，第二个返回 409
        conn.close()
        return 409, "该运行结果已复核过，请勿重复提交"
    # 复核结果与审计日志同一事务提交：与推进/淘汰保持一致的写路径，
    # 避免「复核已保存但没有 REVIEW_AI 日志」的审计断链
    try:
        log_op(user, "AiRun", ai_run["ai_run_id"], "REVIEW_AI",
               {"decision": None}, {"decision": decision}, "SUCCESS", comment, conn=conn)
        conn.commit()
    finally:
        conn.close()
    if diff["changed"]:
        return 200, "复核结果已保存（不覆盖 AI 原始输出）；人工修改已单独留存，与 AI 结果差异 %d 处" % (diff["added"] + diff["removed"])
    return 200, "复核结果已保存（不覆盖 AI 原始输出）"


# --------------------------------------------------------------------------
# 指标
# --------------------------------------------------------------------------
# 告警阈值默认值：面向演示环境，可按实际 SLA 在 config.json 的 thresholds 段覆盖
DEFAULT_THRESHOLDS = {
    "successRateMin": 80.0,      # AI 调用成功率下限（%），低于即告警
    "successRateCritical": 60.0,  # 成功率严重下限（%）
    "avgLatencyMaxMs": 45000.0,  # 平均响应时间上限（毫秒）：推理型接入点单次约 30s，
                                 # 3000ms 是 Mock 时代的默认值，接真实模型会恒定误报
    "deniedOpsMax": 5,           # 24 小时内越权拦截次数上限
    "pendingReviewMax": 3,       # 待复核积压条数上限
}


def thresholds():
    """阈值默认值 + config.json 覆盖。走 current_cfg() 的 mtime 缓存，
    避免每次 /api/metrics 都重新读盘并深拷贝一份默认配置。"""
    t = dict(DEFAULT_THRESHOLDS)
    try:
        cfg_t = current_cfg().get("thresholds") or {}
    except Exception:
        cfg_t = {}
    for k, dv in DEFAULT_THRESHOLDS.items():
        if k in cfg_t:
            try:
                val = float(cfg_t[k])
                t[k] = int(val) if isinstance(dv, int) else val   # 计数值保持整数，比例/毫秒用浮点
            except (TypeError, ValueError):
                t[k] = dv   # 手改配置写错类型时退回默认值，不让一个字符串把指标接口打成 500
    return t


def _alert(level, metric, current, rule, suggestion):
    return {"level": level, "metric": metric, "current": current,
            "rule": rule, "suggestion": suggestion, "triggered": level != "ok"}


def build_alerts(ai, review, security, t):
    """按阈值生成告警条目；每条都带「触发条件 + 处理建议」，未触发也返回（ok 级）。"""
    out = []
    # 1. AI 成功率
    rate = ai["successRate"]
    if ai["total"] == 0:
        out.append(_alert("ok", "AI 调用成功率", "无数据", "≥ %.0f%%" % t["successRateMin"],
                          "尚无 AI 运行记录，指标不参与判定。"))
    elif rate < t["successRateCritical"]:
        out.append(_alert("critical", "AI 调用成功率", "%.1f%%" % rate,
                          "< %.0f%%（严重）/ < %.0f%%（告警）" % (t["successRateCritical"], t["successRateMin"]),
                          "成功率已跌破严重线：立即检查模型接入点可用性与密钥有效性，必要时关闭故障注入；同时确认人工通道可用，避免业务阻塞。"))
    elif rate < t["successRateMin"]:
        out.append(_alert("warn", "AI 调用成功率", "%.1f%%" % rate,
                          "< %.0f%%" % t["successRateMin"],
                          "先看降级/失败原因分布（error_type）：超时占比高则调大 timeout，密钥或额度问题则更换接入点；降级期间业务由人工兜底，不影响推进。"))
    else:
        out.append(_alert("ok", "AI 调用成功率", "%.1f%%" % rate,
                          "≥ %.0f%%" % t["successRateMin"], "正常，按周复核降级占比即可。"))
    # 2. 平均响应时间
    avg = ai["avgLatencyAllMs"]
    if ai["total"] == 0:
        out.append(_alert("ok", "AI 平均响应时间", "无数据", "≤ %.0f ms" % t["avgLatencyMaxMs"], "尚无运行记录。"))
    elif avg > t["avgLatencyMaxMs"]:
        out.append(_alert("warn", "AI 平均响应时间", "%.1f ms" % avg,
                          "> %.0f ms" % t["avgLatencyMaxMs"],
                          "响应时间超过阈值：区分「真实模型慢」与「降级等待被计入」；若是后者，应把降级等待单独统计或缩短超时，避免拉偏平均值掩盖真实模型性能。"))
    else:
        out.append(_alert("ok", "AI 平均响应时间", "%.1f ms" % avg,
                          "≤ %.0f ms" % t["avgLatencyMaxMs"], "正常。"))
    # 3. 越权拦截（24h）
    denied = security["deniedOps24h"]
    if denied > t["deniedOpsMax"]:
        out.append(_alert("warn", "24h 越权拦截次数", "%d 次" % denied,
                          "> %d 次" % t["deniedOpsMax"],
                          "拦截量异常升高：核查是否有账号被越权尝试、前端是否在错误地展示无权限操作入口；若是正常业务误操作，需补权限说明。"))
    else:
        out.append(_alert("ok", "24h 越权拦截次数", "%d 次" % denied,
                          "≤ %d 次" % t["deniedOpsMax"], "正常，拒绝记录已全部入库可审计。"))
    # 4. 待复核积压
    pending = review["pending"]
    if pending > t["pendingReviewMax"]:
        out.append(_alert("warn", "待复核积压", "%d 条" % pending,
                          "> %d 条" % t["pendingReviewMax"],
                          "AI 给出建议但长时间无人复核，等于建议没落地：确认招聘专员排班或提醒机制，积压会影响采纳率统计的代表性。"))
    else:
        out.append(_alert("ok", "待复核积压", "%d 条" % pending,
                          "≤ %d 条" % t["pendingReviewMax"], "正常。"))
    return out


def metrics():
    conn = db()
    q = lambda sql, args=(): conn.execute(sql, args).fetchone()[0]
    total = q("SELECT COUNT(*) FROM ai_runs")
    success = q("SELECT COUNT(*) FROM ai_runs WHERE run_status='SUCCESS'")
    fallback = q("SELECT COUNT(*) FROM ai_runs WHERE run_status='FALLBACK'")
    failed = q("SELECT COUNT(*) FROM ai_runs WHERE run_status='FAILED'")
    avg_all = q("SELECT COALESCE(AVG(latency_ms),0) FROM ai_runs")
    avg_ok = q("SELECT COALESCE(AVG(latency_ms),0) FROM ai_runs WHERE run_status='SUCCESS'")
    reviews = q("SELECT COUNT(*) FROM ai_reviews")
    adopted = q("SELECT COUNT(*) FROM ai_reviews WHERE decision='ADOPT'")
    denied = q("SELECT COUNT(*) FROM op_logs WHERE result='DENIED'")
    denied_24h = q("SELECT COUNT(*) FROM op_logs WHERE result='DENIED' AND created_at >= ?", (now_ms() - 86400000,))
    ops = q("SELECT COUNT(*) FROM op_logs")
    apps = q("SELECT COUNT(*) FROM applications")
    # 各数据源分别取最早时间：以前统一用 op_logs 的最早时间，会把「AI 运行早于日志」
    # 的数据算到窗口外，指标口径说不清。
    source_first = {t: q("SELECT COALESCE(MIN(created_at),0) FROM %s" % t)
                    for t in ("ai_runs", "ai_reviews", "op_logs")}
    first = min([v for v in source_first.values() if v] or [0])
    # 待复核积压：成功跑出建议、但本人尚未复核的运行数
    pending = q("SELECT COUNT(*) FROM ai_runs r WHERE r.run_status IN ('SUCCESS','FALLBACK') "
                "AND COALESCE(r.output_result,'')<>'' "
                "AND NOT EXISTS (SELECT 1 FROM ai_reviews v WHERE v.ai_run_id = r.ai_run_id)")

    # 按来源分组：真实模型 / 本地规则(Mock) / 故障注入，三者的成功率与耗时不可混为一谈
    by_source = {}
    for src_name in ("real", "mock", "fault_injected"):
        sub = [r for r in conn.execute(
            "SELECT run_status, latency_ms FROM ai_runs WHERE source=?", (src_name,)).fetchall()]
        ok_n = len([x for x in sub if x["run_status"] == "SUCCESS"])
        by_source[src_name] = {
            "total": len(sub), "success": ok_n,
            "fallback": len([x for x in sub if x["run_status"] == "FALLBACK"]),
            "failed": len([x for x in sub if x["run_status"] == "FAILED"]),
            "avgLatencyMs": round(sum(x["latency_ms"] or 0 for x in sub) / len(sub), 1) if sub else 0.0,
            "successRate": round(ok_n / len(sub) * 100, 1) if sub else 0.0,
        }

    # 趋势 A：按天聚合（近 14 天；不设窗口时随数据累积会越来越慢）
    by_day = []
    for d, tot, ok_, fb, fl, avg_ms in conn.execute(
            "SELECT strftime('%Y-%m-%d', created_at/1000, 'unixepoch', 'localtime') AS d, "
            "COUNT(*), SUM(run_status='SUCCESS'), SUM(run_status='FALLBACK'), "
            "SUM(run_status='FAILED'), COALESCE(AVG(latency_ms),0) "
            "FROM ai_runs WHERE created_at >= ? GROUP BY d ORDER BY d",
            (now_ms() - 14 * 86400000,)).fetchall():
        by_day.append({"date": d, "total": tot, "success": ok_ or 0, "fallback": fb or 0,
                       "failed": fl or 0, "avgMs": round(avg_ms, 1),
                       "successRate": round((ok_ or 0) / tot * 100, 1) if tot else 0.0})

    # 趋势 B：按小时聚合（分时段统计，最近 24 小时）
    # 桶键必须带日期：只按 '%H' 分组，跨天时 15 点与前一天 15 点会被合并成一行；
    # 排序也必须按完整键，否则 '9' > '15' 的字符串序会把时段排乱。
    by_hour = []
    for bucket, tot, ok_, fb in conn.execute(
            "SELECT strftime('%Y-%m-%d %H', created_at/1000, 'unixepoch', 'localtime') AS b, "
            "COUNT(*), SUM(run_status='SUCCESS'), SUM(run_status='FALLBACK') "
            "FROM ai_runs WHERE created_at >= ? GROUP BY b ORDER BY b",
            (now_ms() - 86400000,)).fetchall():
        date_part, hour_part = bucket.split(" ", 1)
        by_hour.append({"bucket": bucket, "date": date_part, "hour": hour_part,
                        "total": tot, "success": ok_ or 0, "fallback": fb or 0})

    # 趋势 C：最近 N 次运行的耗时（响应时间趋势，直接反映单次抖动）
    recent = []
    for rid, tid, st, lat, src, ca in conn.execute(
            "SELECT ai_run_id, target_id, run_status, latency_ms, source, created_at "
            "FROM ai_runs ORDER BY created_at DESC LIMIT 12").fetchall():
        recent.append({"aiRunId": rid, "targetId": tid, "status": st,
                       "latencyMs": lat, "source": src,
                       "at": datetime.fromtimestamp(ca / 1000).strftime("%H:%M:%S")})
    recent.reverse()
    conn.close()

    ai = {
        "total": total, "success": success, "fallback": fallback, "failed": failed,
        "successRate": round(success / total * 100, 1) if total else 0.0,
        "avgLatencyAllMs": round(avg_all, 1),
        "avgLatencySuccessMs": round(avg_ok, 1),
    }
    review = {"total": reviews, "adopted": adopted, "pending": pending,
              "adoptRate": round(adopted / reviews * 100, 1) if reviews else 0.0}
    security = {"deniedOps": denied, "deniedOps24h": denied_24h,
                "totalOps": ops, "applications": apps}
    t = thresholds()
    alerts = build_alerts(ai, review, security, t)
    triggered = [a for a in alerts if a["triggered"]]
    return {
        "window": {"from": ts_text(first) if first else "-", "to": ts_text(now_ms()),
                   "sources": {k: (ts_text(v) if v else "-") for k, v in source_first.items()},
                   "scope": "当前数据库全部记录（趋势按天仅取近 14 天，按小时仅取近 24 小时）"},
        "ai": ai,
        "aiBySource": by_source,
        "review": review,
        "security": security,
        "thresholds": t,
        "alerts": alerts,
        "alertSummary": {
            "total": len(alerts),
            "triggered": len(triggered),
            "critical": len([a for a in triggered if a["level"] == "critical"]),
            "warn": len([a for a in triggered if a["level"] == "warn"]),
        },
        "trend": {"byDay": by_day, "byHour": by_hour, "recentRuns": recent},
    }


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------
# 恢复核验要核对的关键字段：只比 COUNT(*) 会漏掉「行数一样但内容被改」的情况
# 恢复核验要核对的字段：不只看行数，也不只看「几个摘要字段」。
# 依据实战文档「核对业务记录、人工结果和相关日志」：业务正文、阶段历史、账号、
# AI 输入输出、人工意见、日志前后值与运行配置都要进摘要，否则「摘要相同」证明不了可用。
VERIFY_FIELDS = {
    "applications": ("id,candidate_name,phone,email,id_card,resume_summary,job_id,current_stage,"
                     "owner,interviewer_id,eval_result,notes,reject_reason,created_at,updated_at"),
    "stage_history": "id,app_id,stage,action,operator_id,operator_role,note,created_at",
    "users": "id,username,name,role,password_hash,salt,title",
    "ai_runs": ("ai_run_id,target_id,run_status,output_result,raw_output,normalized_output,"
                "fallback_output,output_type,prompt_version,input_masked,input_summary,error_type"),
    "ai_reviews": ("review_id,ai_run_id,target_id,decision,comment,edited_result,edited_diff,"
                   "operator_id,operator_role,created_at"),
    "op_logs": ("log_id,operator_id,operator_role,target_type,target_id,action,before_value,"
                "after_value,result,reason,created_at"),
    "settings": "key,value",
}

# 稳定排序键：摘要必须按同一顺序拼，否则「行序不同」会被误判成内容不一致
VERIFY_ORDER = {"op_logs": "created_at, log_id", "stage_history": "created_at, id", "settings": "key"}


def table_digest(conn, table, limit=None):
    """对关键字段做规范化摘要，返回 (摘要, 行数)。limit 用于「线上比快照多出新日志」的场景。"""
    cols = VERIFY_FIELDS[table]
    order = VERIFY_ORDER.get(table, cols.split(",")[0])
    sql = "SELECT %s FROM %s ORDER BY %s" % (cols, table, order)
    args = ()
    if limit is not None:
        sql += " LIMIT ?"
        args = (limit,)
    rows = conn.execute(sql, args).fetchall()
    payload = json.dumps([["" if v is None else str(v) for v in tuple(r)] for r in rows],
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16], len(rows)


class Handler(BaseHTTPRequestHandler):
    server_version = "F4ATS/" + APP_VERSION
    started_at = now_ms()

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        sys.stdout.write("[http] %s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, content_type="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        # 响应里有候选人材料、日志与 AI 输出，禁止浏览器与中间代理缓存
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _content_length(self):
        """解析 Content-Length：非法值返回 -1 由调用方转 400。

        原来直接 int(...)，一条 `Content-Length: abc` 就会抛 ValueError 把连接打断，
        客户端只看到「空响应」，既没有状态码也没有可读原因。
        """
        raw = self.headers.get("Content-Length")
        if not raw:
            return 0
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return -1
        return n if n >= 0 else -1

    def _json_body(self):
        """请求体已在 do_POST 中一次性读取并解析，这里只取结果（空体返回 {}）。"""
        return getattr(self, "_body", {}) or {}

    def _token(self):
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "f4_token":
                return v
        return ""

    def _user(self):
        return user_by_token(self._token())

    def _require(self, perm=None):
        user = self._user()
        if not user:
            self._send(401, {"error": "UNAUTHENTICATED", "message": "请先登录"})
            return None
        if perm and not has_perm(user, perm):
            # 已登录用户反复打无权接口会把 PERMISSION_CHECK 刷屏（掩盖真实拒绝行为），
            # 同一人同一权限 5 分钟内只记一条
            if once_in_window("deny|%s|%s" % (user["id"], perm), 5 * 60 * 1000):
                log_op(user, "System", "-", "PERMISSION_CHECK", None, None, "DENIED", "缺少权限：%s" % perm)
            self._send(403, {"error": "FORBIDDEN", "message": "当前角色（%s）无权执行该操作" % user["role"]})
            return None
        return user

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if urlparse(origin).netloc != host:
                self._send(403, {"error": "BAD_ORIGIN", "message": "跨站请求被拒绝"})
                return False
        return True

    # ---------- 路由 ----------
    # 统一异常兜底：任何未预期异常都要变成「可读 500」，而不是让连接被直接断开。
    # 客户端只看到空响应时，既拿不到状态码也拿不到原因，运维排查成本极高。
    def do_GET(self):
        self._guard(self._do_get)

    def do_POST(self):
        self._guard(self._do_post)

    def _guard(self, handler):
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError):
            pass  # 客户端提前断开，不属于服务端故障
        except Exception as exc:                       # noqa: BLE001 —— 兜底就是要接住全部
            traceback.print_exc()
            try:
                self._send(500, {"error": "INTERNAL",
                                 "message": "服务端处理异常（%s），已记录到控制台日志" % type(exc).__name__})
            except Exception:
                pass

    def _do_get(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            return self.api_get(path, parse_qs(parsed.query))
        return self.static(path)

    def _do_post(self):
        if not self._check_origin():
            return
        length = self._content_length()
        if length < 0:
            return self._send(400, {"error": "BAD_CONTENT_LENGTH",
                                    "message": "Content-Length 不合法，应为非负整数"})
        if length > MAX_BODY_BYTES:
            # 超大请求体在 HTTP 层直接拒绝：不读入内存、不进入业务逻辑、不写任何记录
            return self._send(413, {"error": "BODY_TOO_LARGE",
                                    "message": "请求体过大：上限 %d 字节，实际 %d 字节" % (MAX_BODY_BYTES, length)})
        # 请求体只读一次：后面的 _json_body() 取缓存，避免「读两遍 rfile」的隐性依赖
        raw = self.rfile.read(length) if length else b""
        self._body, self._body_err = {}, ""
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    self._body = parsed
                else:
                    self._body_err = "请求体必须是 JSON 对象"
            except Exception:
                self._body_err = "请求体不是合法的 JSON"
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return self._send(404, {"error": "NOT_FOUND"})
        if self._body_err:
            # 明确区分「JSON 写坏了」与「字段没填」，否则前端只能看到「账号或密码错误」这类误导提示
            return self._send(400, {"error": "BAD_JSON", "message": self._body_err})
        return self.api_post(path)

    # ---------- 静态 ----------
    def static(self, path):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        root = os.path.realpath(WEB_DIR)
        full = os.path.realpath(os.path.join(root, rel))
        # 用 commonpath 而不是 startswith：后者会把同前缀的兄弟目录（如 web2/）当成站内文件
        try:
            inside = os.path.commonpath([root, full]) == root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(full):
            return self._send(404, "Not Found", "text/plain; charset=utf-8")
        # 以前只区分 html/css，其余一律当 JS：一旦放进图片或字体就会错标类型
        ctype = STATIC_MIME.get(os.path.splitext(full)[1].lower(),
                                "application/octet-stream")
        with open(full, "rb") as fh:
            self._send(200, fh.read(), ctype)

    # ---------- GET API ----------
    def api_get(self, path, query):
        if path == "/api/health":
            ok, missing = db_health()
            ready = ok == "ok"
            # ready=false 时返回 503：监控和并发测试都靠状态码判定，
            # 以前「库坏了仍返 200 + status=degraded」，探活会误判为健康。
            payload = {"status": "ok" if ready else "degraded", "db": ok, "ready": ready,
                       "missingTables": missing, "instance": INSTANCE_ID,
                       "uptimeSec": int((now_ms() - self.started_at) / 1000), "version": APP_VERSION}
            # 记录数属于运行数据：只有已登录用户才返回。
            # 未登录也能看到 applications/op_logs/ai_runs 的条数，等于匿名探测业务量与运行规模。
            hu = self._user()
            if hu and (has_perm(hu, "view_all") or has_perm(hu, "view_logs")):
                conn = db()
                payload["counts"] = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                                     for t in ("applications", "op_logs", "ai_runs", "ai_reviews")}
                conn.close()
            return self._send(200 if ready else 503, payload)
        if path == "/api/me":
            user = self._user()
            if not user:
                return self._send(401, {"error": "UNAUTHENTICATED"})
            return self._send(200, {"user": user, "perms": sorted(ROLE_PERMS.get(user["role"], []))})

        user = self._require()
        if not user:
            return
        if path == "/api/applications":
            conn = db()
            # 对象范围下推到 SQL：面试官只查本人负责的申请，管理员不查业务表。
            # 原来「全量取再在 Python 里过滤」在数据量上来后是无谓的全表扫描 + 内存拷贝。
            if user["role"] == "INTERVIEWER":
                rows = conn.execute("SELECT * FROM applications WHERE interviewer_id=? ORDER BY id",
                                    (user["id"],)).fetchall()
            elif user["role"] == "ADMIN":
                rows = []      # 管理员不查看候选人材料
            else:
                rows = conn.execute("SELECT * FROM applications ORDER BY id").fetchall()
            conn.close()
            visible = []
            for r in rows:
                if can_view(user, r):   # 与上面的 SQL 条件同源，保留为兜底（角色规则变更时不至于越权）
                    item = view_app(user, r)
                    item["permissions"] = permissions_for(user, r)
                    visible.append(item)
            payload = {"items": visible, "visible": len(visible)}
            # 全量条数只回给能看到全部数据的角色：面试官拿到 total 等于被告知
            # 「库里一共有多少人」，与「仅可见本人负责对象」的边界不一致
            if has_perm(user, "view_all"):
                payload["total"] = len(rows)
            return self._send(200, payload)

        m = re.match(r"^/api/applications/([A-Za-z0-9]+)$", path)
        if m:
            app = get_app(m.group(1))
            if not app:
                return self._send(404, {"error": "NOT_FOUND", "message": "申请不存在"})
            if not can_view(user, app):
                log_op(user, "Application", app["id"], "VIEW", None, None, "DENIED", "无对象范围访问权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "该申请不在你的可见范围内"})
            # 成功查看也留痕：回答「AI 建议被谁看过」，而不是只记录被拒绝的访问。
            # 同一人 5 分钟内重复打开同一对象不重复记，避免浏览动作把日志刷屏。
            if should_log_view(user, app["id"]):
                log_op(user, "Application", app["id"], "VIEW", None, None, "SUCCESS", "查看申请详情与 AI 建议")
            conn = db()
            history = conn.execute("SELECT * FROM stage_history WHERE app_id=? ORDER BY id ASC", (app["id"],)).fetchall()
            runs = conn.execute("SELECT * FROM ai_runs WHERE target_id=? ORDER BY created_at DESC LIMIT 10", (app["id"],)).fetchall()
            run_total = conn.execute("SELECT COUNT(*) c FROM ai_runs WHERE target_id=?", (app["id"],)).fetchone()["c"]
            latest_row = conn.execute("SELECT * FROM ai_runs WHERE target_id=? AND run_status='SUCCESS' "
                                      "ORDER BY created_at DESC LIMIT 1", (app["id"],)).fetchone()
            reviews = conn.execute("SELECT * FROM ai_reviews WHERE target_id=? ORDER BY created_at DESC", (app["id"],)).fetchall()
            conn.close()
            is_hr = user["role"] == "HR"
            hist_view = []
            for h in history:
                d = dict(h)
                if not is_hr:
                    d["note"] = mask_text(d.get("note") or "")
                hist_view.append(d)
            rev_view = []
            for r in reviews:
                d = dict(r)
                if not is_hr:
                    d["comment"] = mask_text(d.get("comment") or "")
                    d["edited_result"] = mask_text(d.get("edited_result") or "")
                    d["edited_diff"] = mask_text(d.get("edited_diff") or "")
                rev_view.append(d)
            return self._send(200, {
                "application": view_app(user, app),
                "permissions": permissions_for(user, app),
                "stageOrder": STAGES,
                "history": hist_view,
                "aiRuns": [ai_run_view(user, r) for r in runs],
                "aiRunTotal": run_total,
                "latestSuccess": ai_run_view(user, latest_row) if latest_row else None,
                "reviews": rev_view,
            })

        if path == "/api/logs":
            # 操作日志与 AI 运行记录属于审计数据：仅招聘专员与管理员可读，
            # 面试官只能通过详情页看自己负责对象的最新 AI 建议（见 2.1 权限矩阵）
            if not (has_perm(user, "view_logs") or user["role"] == "HR"):
                log_op(user, "System", "logs", "VIEW_LOGS", None, None, "DENIED", "角色无日志查看权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权查看操作日志与运行记录"})
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except (TypeError, ValueError):
                return self._send(400, {"error": "BAD_LIMIT", "message": "limit 必须是 1-200 的整数"})
            limit = max(1, min(limit, 200))
            exclude = (query.get("exclude") or [""])[0].upper()
            kind = (query.get("type") or ["op"])[0]
            # 拼错的 type 以前会静默返回操作日志却回显 "type":"bogus"，契约与实际不符
            if kind not in ("op", "ai", "review"):
                return self._send(400, {"error": "BAD_TYPE", "message": "type 只能是 op / ai / review"})
            conn = db()
            if kind == "ai":
                rows = conn.execute("SELECT * FROM ai_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            elif kind == "review":
                rows = conn.execute("SELECT * FROM ai_reviews ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            elif exclude == "VIEW":
                rows = conn.execute("SELECT * FROM op_logs WHERE action<>'VIEW' ORDER BY created_at DESC LIMIT ?",
                                    (limit,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM op_logs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            conn.close()
            # AI 运行记录同样按角色裁剪：input_masked 里是完整模型输入（含简历正文），
            # 管理员能读日志不等于能看候选人材料，必须在这里再裁一次
            if kind == "ai":
                rows = [ai_run_view(user, r) for r in rows]
            return self._send(200, {"items": [dict(r) for r in rows], "type": kind, "exclude": exclude})

        if path == "/api/metrics":
            if not (has_perm(user, "view_metrics") or user["role"] == "HR"):
                return self._send(403, {"error": "FORBIDDEN", "message": "无权查看运行指标"})
            return self._send(200, metrics())

        if path == "/api/admin/settings":
            if not has_perm(user, "admin_ops"):
                return self._send(403, {"error": "FORBIDDEN"})
            return self._send(200, {"faultMode": get_setting("fault_mode", "none"),
                                    "aiConfigured": bool(current_cfg()["ai"]["apiKey"]),
                                    "model": current_cfg()["ai"]["model"] or "（未配置，使用 mock/规则引擎）",
                                    "baseUrl": current_cfg()["ai"]["baseUrl"] or "（未配置）"})

        if path == "/api/backups":
            if not has_perm(user, "admin_ops"):
                return self._send(403, {"error": "FORBIDDEN"})
            files = sorted([f for f in os.listdir(BACKUP_DIR) if f.startswith("f4_backup_") and f.endswith(".db")], reverse=True)
            return self._send(200, {"items": files})

        return self._send(404, {"error": "NOT_FOUND"})

    # ---------- POST API ----------
    def api_post(self, path):
        if path == "/api/login":
            body = self._json_body()
            username = sval(body, "username").strip()
            # 登录是唯一一条「未登录即可触发」的写路径：先看限流，再校验密码。
            # 不做这一步，密码可被低成本爆破，且每次失败都写一行 op_logs，匿名就能把日志灌大。
            key = "%s|%s" % (self.client_address[0], username or "-")
            blocked, retry = login_blocked(key)
            if blocked:
                return self._send(429, {"error": "TOO_MANY_ATTEMPTS",
                                        "message": "登录失败次数过多，请 %d 秒后再试" % retry})
            result, err = login(username, sval(body, "password"))
            if err:
                # 复用统一审计写入：operator_id 与其它失败日志同为 anonymous，
                # 尝试登录的账号写在 target_id，避免同一类日志出现两种口径。
                # 窗口内只记首条与触发限流那一条，其余失败不再放大日志量。
                if note_login_fail(key):
                    log_op(None, "User", username or "-", "LOGIN", None, None, "FAILED", err)
                return self._send(401, {"error": "LOGIN_FAILED", "message": err})
            clear_login_fail(key)
            cookie = "f4_token=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=28800" % result["token"]
            return self._send(200, {"user": result["user"]}, extra_headers={"Set-Cookie": cookie})

        if path == "/api/logout":
            user = self._user()
            if user:
                conn = db()
                conn.execute("DELETE FROM sessions WHERE token_hash=?", (sha256(self._token()),))
                conn.commit()
                conn.close()
                log_op(user, "User", user["id"], "LOGOUT", None, None, "SUCCESS")
            return self._send(200, {"ok": True}, extra_headers={"Set-Cookie": "f4_token=; Path=/; Max-Age=0"})

        user = self._require()
        if not user:
            return

        # 新增候选人：看板的数据来源，只有 HR 能录入；面试官/管理员直接调接口 403
        if path == "/api/applications":
            if not has_perm(user, "create_app"):
                log_op(user, "Application", "-", "CREATE", None, None, "DENIED", "角色无新增候选人权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权新增候选人"})
            code, msg, app_id = create_app(user, self._json_body())
            if code != 200:
                log_op(user, "Application", app_id or "-", "CREATE", None, None, "FAILED", msg)
            return self._send(code, {"message": msg, "ok": code == 200, "id": app_id})

        m = re.match(r"^/api/applications/([A-Za-z0-9]+)/evaluate$", path)
        if m:
            app = get_app(m.group(1))
            if not app:
                return self._send(404, {"error": "NOT_FOUND"})
            if not has_perm(user, "evaluate"):
                log_op(user, "Application", app["id"], "EVALUATE", None, None, "DENIED", "角色无面试评估权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权提交面试评估"})
            if not can_view(user, app):
                log_op(user, "Application", app["id"], "EVALUATE", None, None, "DENIED", "对象范围外")
                return self._send(403, {"error": "FORBIDDEN", "message": "该申请不在你的可见范围内"})
            code, msg = evaluate_app(user, app, sval(self._json_body(), "comment"))
            if code != 200:
                log_op(user, "Application", app["id"], "EVALUATE", None, None, "FAILED", msg)
            return self._send(code, {"message": msg, "ok": code == 200})

        m = re.match(r"^/api/applications/([A-Za-z0-9]+)/stage$", path)
        if m:
            app = get_app(m.group(1))
            if not app:
                return self._send(404, {"error": "NOT_FOUND"})
            if not has_perm(user, "advance"):
                log_op(user, "Application", app["id"], "CHANGE_STAGE", None, None, "DENIED", "角色无推进权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权推进申请阶段"})
            if not can_view(user, app):
                log_op(user, "Application", app["id"], "CHANGE_STAGE", None, None, "DENIED", "对象范围外")
                return self._send(403, {"error": "FORBIDDEN", "message": "该申请不在你的可见范围内"})
            body = self._json_body()
            code, msg = advance_stage(user, app, sval(body, "toStage"), sval(body, "note"))
            if code != 200:
                log_op(user, "Application", app["id"], "CHANGE_STAGE",
                       {"stage": app["current_stage"]}, {"stage": sval(body, "toStage")}, "FAILED", msg)
            return self._send(code, {"message": msg, "ok": code == 200})

        m = re.match(r"^/api/applications/([A-Za-z0-9]+)/reject$", path)
        if m:
            app = get_app(m.group(1))
            if not app:
                return self._send(404, {"error": "NOT_FOUND"})
            if not has_perm(user, "reject"):
                log_op(user, "Application", app["id"], "REJECT", None, None, "DENIED", "角色无淘汰权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权淘汰申请"})
            body = self._json_body()
            code, msg = reject_app(user, app, sval(body, "reasonCode") or "其他", sval(body, "reason"))
            if code != 200:
                log_op(user, "Application", app["id"], "REJECT", {"stage": app["current_stage"]}, None, "FAILED", msg)
            return self._send(code, {"message": msg, "ok": code == 200})

        m = re.match(r"^/api/applications/([A-Za-z0-9]+)/ai-run$", path)
        if m:
            app = get_app(m.group(1))
            if not app:
                return self._send(404, {"error": "NOT_FOUND"})
            if not has_perm(user, "run_ai"):
                log_op(user, "Application", app["id"], "RUN_AI", None, None, "DENIED", "角色无触发 AI 权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权触发 AI 分析"})
            if app["current_stage"] in TERMINAL:
                return self._send(409, {"error": "TERMINAL", "message": "申请已终态，无需再执行 AI 分析"})
            if app["current_stage"] not in STAGES:
                log_op(user, "Application", app["id"], "RUN_AI", None, None, "FAILED", "当前阶段非法")
                return self._send(409, {"error": "DATA_INVALID", "message": "当前阶段不在合法阶段列表内，请先修正数据"})
            rec, msg = run_ai(app, current_cfg())
            log_result = "SUCCESS" if rec["status"] == "SUCCESS" else "FAILED"
            log_op(user, "Application", app["id"], "RUN_AI", None,
                   {"aiRunId": rec["aiRunId"], "status": rec["status"], "errorType": rec["errorType"]},
                   log_result, msg)
            return self._send(200, {"run": rec, "message": msg})

        m = re.match(r"^/api/ai-runs/([A-Za-z0-9]+)/review$", path)
        if m:
            if not has_perm(user, "review"):
                log_op(user, "AiRun", m.group(1), "REVIEW_AI", None, None, "DENIED", "角色无复核权限")
                return self._send(403, {"error": "FORBIDDEN", "message": "当前角色无权复核 AI 建议"})
            conn = db()
            ai_run = conn.execute("SELECT * FROM ai_runs WHERE ai_run_id=?", (m.group(1),)).fetchone()
            conn.close()
            if not ai_run:
                return self._send(404, {"error": "NOT_FOUND", "message": "AI 运行记录不存在"})
            body = self._json_body()
            code, msg = review_ai(user, ai_run, sval(body, "decision"), sval(body, "comment"),
                                  sval(body, "editedResult"))
            return self._send(code, {"message": msg, "ok": code == 200})

        if path == "/api/admin/fault":
            if not has_perm(user, "admin_ops"):
                return self._send(403, {"error": "FORBIDDEN"})
            mode = (sval(self._json_body(), "mode") or "none").strip()
            if mode not in ("none", "fail", "timeout", "badjson", "missing"):
                return self._send(400, {"error": "BAD_MODE"})
            before_mode = get_setting("fault_mode", "none")   # 先读旧值，再改，否则审计里前后一样
            set_setting("fault_mode", mode)
            log_op(user, "System", "fault_mode", "SET_FAULT", {"mode": before_mode}, {"mode": mode}, "SUCCESS")
            return self._send(200, {"mode": mode})

        if path == "/api/admin/backup":
            if not has_perm(user, "admin_ops"):
                return self._send(403, {"error": "FORBIDDEN"})
            # 文件名精确到毫秒：同一秒连点两次「备份」时，秒级命名会让后一次静默覆盖前一次，
            # 审计日志里出现两条 BACKUP 指向同一个文件，前一份备份实际已经丢失。
            base_name = "f4_backup_%s.db" % datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            os.makedirs(BACKUP_DIR, exist_ok=True)   # 目录被清理/权限变更后不再直接抛异常
            # 毫秒仍可能撞车（并发备份/时钟精度）：用 O_EXCL 独占创建占位，
            # 撞名就加 _r1/_r2 重试，而不是让 sqlite 直接打开别人的文件静默覆盖。
            name, dst = base_name, os.path.join(BACKUP_DIR, base_name)
            for attempt in range(6):
                cand = base_name if attempt == 0 else base_name[:-3] + "_r%d.db" % attempt
                cand_path = os.path.join(BACKUP_DIR, cand)
                try:
                    fd = os.open(cand_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                except FileExistsError:
                    continue
                except OSError as exc:
                    return self._send(500, {"error": "BACKUP_IO", "message": "备份文件创建失败：%s" % exc})
                name, dst = cand, cand_path
                break
            else:
                return self._send(500, {"error": "BACKUP_NAME_CONFLICT",
                                        "message": "备份文件名连续冲突，请稍后重试"})
            src = sqlite3.connect(DB_PATH)
            target = sqlite3.connect(dst)
            try:
                with target:
                    src.backup(target)
                src.close()
                target.close()
                size = os.path.getsize(dst)
                digest = hashlib.sha256(open(dst, "rb").read()).hexdigest()[:32]
            except Exception as exc:
                # 备份没成功就不能留下「成功」日志：先删半成品，再记 FAILED
                try:
                    src.close(); target.close()
                except Exception:
                    pass
                try:
                    if os.path.exists(dst):
                        os.remove(dst)
                except OSError:
                    pass
                log_op(user, "System", name, "BACKUP", None, {"file": name}, "FAILED", "备份失败：%s" % exc)
                raise
            # 文件落盘且可读后才写成功日志
            lid = log_op(user, "System", name, "BACKUP", None, {"file": name, "size": size}, "SUCCESS")
            # 把这条日志补写进备份副本：否则恢复核对时 op_logs 永远比线上少 1 条
            try:
                bconn = sqlite3.connect(dst)
                bconn.execute("ATTACH DATABASE ? AS live", (DB_PATH,))
                bconn.execute("INSERT OR IGNORE INTO op_logs SELECT * FROM live.op_logs WHERE log_id=?", (lid,))
                bconn.commit(); bconn.close()
            except Exception:
                pass
            return self._send(200, {"file": name, "size": size, "sha256": digest, "path": dst})

        if path == "/api/admin/restore-verify":
            if not has_perm(user, "admin_ops"):
                return self._send(403, {"error": "FORBIDDEN"})
            body = self._json_body()
            name = sval(body, "file").strip()
            # 备份文件名只接受「本系统生成的备份」这一种形态，禁止任何路径分隔符与 ..，
            # 避免用 ../../xxx 把目录外的文件当备份复制进来
            if not re.match(r"^f4_backup_\d{8}_\d{6}(_\d{3})?(_r\d{1,2})?\.db$", name):
                return self._send(400, {"error": "BAD_FILE", "message": "备份文件名不合法，只接受 f4_backup_YYYYMMDD_HHMMSS[_mmm][_rN].db"})
            src = os.path.realpath(os.path.join(BACKUP_DIR, name))
            base = os.path.realpath(BACKUP_DIR)
            if os.path.dirname(src) != base or not os.path.isfile(src):
                return self._send(404, {"error": "NOT_FOUND", "message": "备份文件不存在"})
            # 每次核验用独立临时目录：以前共用并先删 restore_test.db，
            # 两个请求同时核验会互相覆盖/删掉对方正在读的文件。
            tmpdir = tempfile.mkdtemp(prefix="restore_", dir=BACKUP_DIR)
            restored = os.path.join(tmpdir, "restore_verify.db")
            shutil.copy2(src, restored)
            try:
                conn = sqlite3.connect(restored)
                conn.row_factory = sqlite3.Row
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
                counts, digests = {}, {}
                for t in VERIFY_FIELDS:
                    digests[t], counts[t] = table_digest(conn, t)
                last = conn.execute("SELECT log_id,action,result FROM op_logs ORDER BY created_at DESC LIMIT 1").fetchone()
                # 可用性探针：证明副本不只是「摘要对得上」，而是真的能登录、能查业务、能查人工结果
                probes = []
                urows = conn.execute("SELECT username,password_hash,salt FROM users").fetchall()
                probes.append({
                    "name": "login",
                    "ok": bool(urows) and all((r["password_hash"] or "") and (r["salt"] or "") for r in urows),
                    "detail": "users=%d，均含口令哈希与盐" % len(urows),
                })
                arow = conn.execute("SELECT id,candidate_name,current_stage FROM applications "
                                    "ORDER BY id LIMIT 1").fetchone()
                probes.append({
                    "name": "application",
                    "ok": bool(arow and (arow["candidate_name"] or "")),
                    "detail": "%s / %s" % (arow["id"], arow["current_stage"]) if arow else "无申请记录",
                })
                rrow = conn.execute("SELECT review_id,decision FROM ai_reviews "
                                    "ORDER BY created_at DESC LIMIT 1").fetchone()
                probes.append({
                    "name": "review",
                    "ok": True if not rrow else bool(rrow["review_id"]),
                    "detail": "%s / %s" % (rrow["review_id"], rrow["decision"]) if rrow else "无复核记录（跳过）",
                })
                srow = conn.execute("SELECT value FROM settings WHERE key='fault_mode'").fetchone()
                probes.append({
                    "name": "settings",
                    "ok": srow is not None,
                    "detail": "fault_mode=%s" % (srow["value"] if srow else "-"),
                })
                conn.close()
            except sqlite3.DatabaseError as exc:
                # 备份文件被截断、被占用或根本不是 SQLite 文件：这是运维真实会遇到的情况，
                # 应给出「哪个文件坏了」的可读结论，而不是把连接断掉
                try:
                    conn.close()
                except Exception:
                    pass
                shutil.rmtree(tmpdir, ignore_errors=True)
                log_op(user, "System", name, "RESTORE_VERIFY", None, {"error": str(exc)[:120]}, "FAILED", "备份文件不可读")
                return self._send(400, {"error": "BAD_BACKUP",
                                        "message": "备份文件不是有效的 SQLite 数据库（可能已损坏或被截断）：%s" % name})

            # 与线上库逐表比对关键字段（不再只比行数）
            conn = db()
            field_checks, live_counts = [], {}
            for t in VERIFY_FIELDS:
                # 日志表线上可能多出备份之后的新行，只比「快照长度」的前缀
                limit = counts[t] if t == "op_logs" else None
                live_digest, live_rows = table_digest(conn, t, limit)
                live_counts[t] = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                field_checks.append({
                    "table": t,
                    "fields": VERIFY_FIELDS[t],
                    "restoredRows": counts[t],
                    "liveRows": live_counts[t],
                    "restoredDigest": digests[t],
                    "liveDigest": live_digest,
                    "matched": digests[t] == live_digest,
                })
            conn.close()

            probes_ok = all(p["ok"] for p in probes)
            matched = (all(c["matched"] for c in field_checks)
                       and integrity == "ok" and probes_ok)
            drift = [c["table"] for c in field_checks if not c["matched"]]
            if integrity != "ok":
                drift = drift + ["integrity:%s" % integrity]
            drift = drift + ["probe:%s" % p["name"] for p in probes if not p["ok"]]
            shutil.rmtree(tmpdir, ignore_errors=True)
            log_op(user, "System", name, "RESTORE_VERIFY", None,
                   {"matched": matched, "drift": drift, "rows": counts,
                    "tables": len(field_checks), "probes": [p["name"] for p in probes if p["ok"]]},
                   "SUCCESS" if matched else "FAILED",
                   "恢复核验%s：%d 张表 + %d 项探针" % ("通过" if matched else "未通过",
                                                     len(field_checks), len(probes)))
            return self._send(200, {"file": name, "integrity": integrity,
                                    "restoredCounts": counts, "liveCounts": live_counts,
                                    "matched": matched, "ready": matched,
                                    "fieldChecks": field_checks, "drift": drift,
                                    "verifiedTables": list(VERIFY_FIELDS), "probes": probes,
                                    "logDelta": live_counts["op_logs"] - counts["op_logs"],
                                    "lastLog": dict(last) if last else None,
                                    "restorePath": restored})

        return self._send(404, {"error": "NOT_FOUND"})


def port_in_use(host, port):
    """端口是否已有服务在监听。

    Windows 的 SO_REUSEADDR 语义允许第二个进程绑定同一端口而不报错，
    结果是两个实例同时「启动成功」并抢答请求——数据虽然共用一个库，
    但限流计数、AI 运行会各算各的，排查时极易误判。必须显式探测。
    """
    probe = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    try:
        with socket.create_connection((probe, port), timeout=0.6):
            return True
    except OSError:
        return False


def main():
    cfg = load_config()
    init_db(force="--reset" in sys.argv)
    port = int(os.environ.get("F4_PORT", cfg["port"]))
    host = cfg["host"]
    if port_in_use(host, port):
        print("=" * 64)
        print("[启动失败] %s:%d 已有服务在监听，可能已经启动过一个实例。" % (host, port))
        print("  处理方式：")
        print("  1) 直接使用已运行的实例：http://127.0.0.1:%d" % port)
        print("  2) 换端口启动：F4_PORT=8089 python server.py（或改 config.json 的 port）")
        print("  3) 确认要重启：先停掉旧进程（任务管理器或 taskkill），再启动")
        print("  4) 想确认是谁占用：netstat -ano | findstr :%d" % port)
        print("=" * 64)
        sys.exit(1)


    print("=" * 64)
    print(" F4 · 招聘单点模块生产级交付演示  %s" % APP_VERSION)
    print(" 访问地址: http://%s:%d" % (host, port))
    print(" 演示账号: hr01/hr123456 · iv01/iv123456 · admin/admin123456")
    print(" 数据库  : %s" % DB_PATH)
    print(" AI 配置 : %s" % ("已配置真实模型" if cfg["ai"]["apiKey"] else "未配置密钥 → mock/规则引擎（可用故障注入演示异常）"))
    if host in ("127.0.0.1", "localhost"):
        print(" 访问范围: 仅本机（他人无法访问）；需共享时把 config.json 的 host 改为 0.0.0.0")
    # 绑定失败要给出可执行的中文提示：端口被占用是本地跑起来最常见的失败，
    # 原来的 traceback 只会显示「Address already in use」，看不出该改哪里。
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        print("=" * 64)
        print("[启动失败] 无法监听 %s:%d（%s）" % (host, port, exc))
        print("  可能原因与处理：")
        print("  1) 端口已被占用：换一个端口，改 config.json 的 port，或临时用 F4_PORT=8089 python server.py")
        print("  2) 端口被系统保留/权限不足：换一个 1024 以上、未被系统保留的端口，或用管理员权限运行")
        print("  3) 要让局域网其他人访问：把 config.json 的 host 改成 0.0.0.0，并在防火墙放行该端口")
        print("=" * 64)
        sys.exit(1)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[stop] 服务已停止，数据已保存在 SQLite 中")
        httpd.server_close()


if __name__ == "__main__":
    main()
